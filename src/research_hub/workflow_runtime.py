"""Deterministic, resumable state manager for research workflows.

The runtime deliberately does not execute research tools.  It owns the durable
state, validates human decisions, guards external-write idempotency, and hands
an exact next action to CLI or MCP callers.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, FormatChecker

from research_hub.locks import file_lock


CURRENT_SCHEMA_VERSION = "1.1"
SUPPORTED_SCHEMA_VERSIONS = {"1.0", CURRENT_SCHEMA_VERSION}
DEFAULT_STATE_PATH = Path(".research") / "workflow_state.yml"
POLICY_ENV = "RESEARCH_HUB_AGENT_POLICY"
CHECKPOINT_ENV = "RESEARCH_HUB_AGENT_CHECKPOINT"
HUMAN_KEYS_ENV = "AGENT_COLLAB_HUMAN_KEYS_JSON"
TERMINAL_STATUSES = {"completed", "cancelled", "declined"}
_LOCAL_TTY_CONFIRMATION = object()


class WorkflowContractError(ValueError):
    """Raised when state or an optional harness contract fails closed."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_hash(value: Any) -> str:
    payload = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _schema_path(version: str) -> Path:
    if version != CURRENT_SCHEMA_VERSION:
        raise WorkflowContractError(f"no bundled JSON schema for workflow version: {version}")
    return (
        Path(__file__).with_name("skills_data")
        / "research-workflow-orchestrator"
        / "references"
        / "workflow-state.schema.json"
    )


def _load_schema(version: str) -> dict[str, Any]:
    if version not in SUPPORTED_SCHEMA_VERSIONS:
        raise WorkflowContractError(f"unsupported workflow schema version: {version}")
    try:
        return json.loads(_schema_path(version).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise WorkflowContractError(f"cannot load workflow schema {version}: {exc}") from exc


def _is_design_brief_path(raw_path: str) -> bool:
    normalized = raw_path.replace("\\", "/").strip()
    if not normalized:
        return False
    return Path(normalized).name.lower() == "design_brief.md"


def _pending_envelope_hash(pending: dict[str, Any]) -> str:
    """Hash a pending gated action envelope, excluding volatile/hash bookkeeping."""

    return _canonical_hash(
        {
            key: value
            for key, value in pending.items()
            if key not in {"action_hash", "prepared_at", "retry_count"}
        }
    )


def _raw_path_is_linked(path: str | Path) -> bool:
    raw_p = Path(path).expanduser()
    if raw_p.drive and not raw_p.is_absolute():
        return True
    skip_posix_system = {Path("/var"), Path("/tmp"), Path("/etc")} if sys.platform == "darwin" else set()
    if raw_p.is_absolute():
        cur_raw = Path(raw_p.anchor) if raw_p.anchor else Path("/")
        raw_parts = raw_p.parts[1:] if raw_p.anchor else raw_p.parts
    else:
        cwd = Path.cwd()
        for anc in reversed([cwd, *cwd.parents]):
            if anc not in skip_posix_system and _is_linked_path(anc):
                return True
        cur_raw = cwd
        raw_parts = raw_p.parts
    if cur_raw not in skip_posix_system and _is_linked_path(cur_raw):
        return True
    for part in raw_parts:
        if part in ("", "."):
            continue
        if part == "..":
            cur_raw = cur_raw.parent
            continue
        cur_raw = cur_raw / part
        if cur_raw not in skip_posix_system and _is_linked_path(cur_raw):
            return True
    return False


def _rel_traverses_link(base_root: Path, rel_obj: Path) -> bool:
    cur = base_root
    if _is_linked_path(cur):
        return True
    for part in rel_obj.parts:
        if part in ("", "."):
            continue
        if part == "..":
            if cur == base_root:
                return True
            cur = cur.parent
            continue
        cur = cur / part
        if _is_linked_path(cur):
            return True
    return False


def _state_path_is_linked(path: str | Path) -> bool:
    """Return True when the workflow state file or its project hierarchy traverses a symlink/reparse point."""
    raw_p = Path(path).expanduser()
    if _raw_path_is_linked(raw_p):
        return True

    abs_state = Path(os.path.abspath(raw_p))
    if _is_linked_path(abs_state):
        return True
    parent = abs_state.parent
    if parent.name.lower() == ".research":
        base = parent.parent
        check_nodes = [parent, abs_state]
        expected_rel = Path(parent.name) / abs_state.name
    elif parent.parent.name.lower() == "projects" and parent.parent.parent.name.lower() == ".research":
        base = parent.parent.parent.parent
        check_nodes = [parent.parent.parent, parent.parent, parent, abs_state]
        expected_rel = Path(parent.parent.parent.name) / parent.parent.name / parent.name / abs_state.name
    else:
        return _is_linked_path(parent)
    for node in check_nodes:
        if _is_linked_path(node):
            return True
    try:
        return abs_state.resolve() != (base.resolve() / expected_rel)
    except OSError:
        return True


def _derive_workflow_roots(state_path: str | Path) -> tuple[Path, Path | None, str | None]:
    """Return (project_root, nested_project_dir, nested_project_id) for a state path."""

    resolved_state = Path(state_path).expanduser().resolve()
    if resolved_state.parent.name.lower() == ".research":
        return resolved_state.parent.parent.resolve(), None, None
    if (
        resolved_state.parent.parent.name.lower() == "projects"
        and resolved_state.parent.parent.parent.name.lower() == ".research"
    ):
        workspace_root = resolved_state.parent.parent.parent.parent.resolve()
        return workspace_root, resolved_state.parent.resolve(), resolved_state.parent.name
    return resolved_state.parent.resolve(), None, None


_POST_DESIGN_ARTIFACT_STAGES = frozenset({"execute", "write", "release"})


def _normalize_owned_receipt_rel(raw_path: Any, resolved_root: Path) -> str | None:
    import posixpath

    if not isinstance(raw_path, str):
        return None
    cleaned = raw_path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/"):
        return None
    raw_obj = Path(cleaned)
    if raw_obj.is_absolute() or raw_obj.anchor or ".." in raw_obj.parts:
        return None
    norm = posixpath.normpath(cleaned)
    if not norm or norm in {".", ".."} or norm.startswith("../"):
        return None
    cur = resolved_root
    for part in Path(norm).parts:
        cur = cur / part
        if _is_linked_path(cur):
            return None
    try:
        cand = (resolved_root / norm).resolve()
    except OSError:
        return None
    if not cand.is_relative_to(resolved_root) or cand != (resolved_root / norm):
        return None
    return cand.relative_to(resolved_root).as_posix()


def _receipt_member_verified_on_disk(
    raw_path: Any,
    expected_sha: Any,
    resolved_root: Path,
) -> str | None:
    norm_rel = _normalize_owned_receipt_rel(raw_path, resolved_root)
    if not norm_rel:
        return None
    if not isinstance(expected_sha, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha.strip()):
        return None
    try:
        cand = (resolved_root / norm_rel).resolve()
        if not cand.is_file():
            return None
        actual_sha = hashlib.sha256(cand.read_bytes()).hexdigest().lower()
    except OSError:
        return None
    if actual_sha != expected_sha.strip().lower():
        return None
    return norm_rel


def _strict_project_member(
    candidate: Path,
    nested_project_dir: Path,
    resolved_root: Path,
    raw_rel_obj: Path | None = None,
) -> bool:
    if not candidate.is_relative_to(nested_project_dir):
        return False
    expected_pid = nested_project_dir.name
    try:
        rel_parts = candidate.relative_to(resolved_root).parts
    except ValueError:
        return False
    if len(rel_parts) >= 3 and rel_parts[0].lower() == ".research" and rel_parts[1].lower() == "projects":
        if rel_parts[2] != expected_pid:
            return False
    if raw_rel_obj is not None:
        raw_parts = raw_rel_obj.parts
        if len(raw_parts) >= 3 and raw_parts[0].lower() == ".research" and raw_parts[1].lower() == "projects":
            if raw_parts[2] != expected_pid:
                return False
    return True


def _receipt_member_in_trusted_root(
    raw_path: object,
    resolved_root: Path,
    trusted_wf_root: Path,
) -> bool:
    """Lexically/structurally check that a receipt member path stays inside trusted_wf_root before reading it."""
    if not isinstance(raw_path, str):
        return True
    cleaned = raw_path.strip()
    if not cleaned:
        return True
    rel_obj = Path(cleaned)
    if rel_obj.is_absolute() or ".." in rel_obj.parts or _rel_traverses_link(resolved_root, rel_obj):
        return False
    cand = (resolved_root / rel_obj).resolve()
    return cand.is_relative_to(resolved_root) and cand.is_relative_to(trusted_wf_root)


def _nested_project_owned_paths(
    nested_project_dir: Path,
    resolved_root: Path,
    *,
    trusted_wf_root: Path | None = None,
) -> set[str]:
    from research_hub.run_provenance import (
        _design_brief_for_project,
        _load_receipt_validator,
        _verify_loaded_receipts,
        load_run_receipts,
    )

    owned: set[str] = set()
    try:
        canonical_brief = _design_brief_for_project(resolved_root, nested_project_dir.name)
        if trusted_wf_root is not None and not canonical_brief.resolve().is_relative_to(trusted_wf_root):
            return owned
        if not canonical_brief.is_file():
            return owned
        current_brief_sha = hashlib.sha256(canonical_brief.read_bytes()).hexdigest().lower()
    except (ValueError, OSError):
        return owned
    if not current_brief_sha:
        return owned
    try:
        receipts = load_run_receipts(resolved_root, nested_project_dir.name)
    except (ValueError, OSError):
        return owned
    if trusted_wf_root is not None:
        scoped_receipts: list[dict[str, Any]] = []
        for rec in receipts:
            if not isinstance(rec, dict) or rec.get("_corrupt"):
                continue
            member_paths: list[object] = []
            for key in ("inputs", "outputs"):
                entries = rec.get(key)
                if isinstance(entries, list):
                    for item in entries:
                        if isinstance(item, dict):
                            member_paths.append(item.get("path"))
            exec_block = rec.get("execution")
            if isinstance(exec_block, dict):
                member_paths.append(exec_block.get("script_path"))
            if all(_receipt_member_in_trusted_root(p, resolved_root, trusted_wf_root) for p in member_paths):
                scoped_receipts.append(rec)
        receipts = scoped_receipts
    validator = _load_receipt_validator()
    try:
        verification = _verify_loaded_receipts(
            resolved_root, nested_project_dir.name, receipts, validator=validator, strict=True
        )
    except (ValueError, OSError):
        return owned
    failed_runs = set(verification.get("failed_run_ids") or ())
    for rec in receipts:
        if not isinstance(rec, dict) or rec.get("_corrupt"):
            continue
        if str(rec.get("run_id") or "") in failed_runs:
            continue
        if list(validator.iter_errors(rec)):
            continue
        rev = rec.get("design_revision") if isinstance(rec.get("design_revision"), dict) else {}
        rec_brief_sha = str(rev.get("brief_sha256") or "").strip().lower()
        if rec_brief_sha != current_brief_sha:
            continue
        raw_inputs = rec.get("inputs") if isinstance(rec.get("inputs"), list) else []
        raw_outputs = rec.get("outputs") if isinstance(rec.get("outputs"), list) else []
        for item in raw_inputs + raw_outputs:
            if isinstance(item, dict):
                norm_rel = _receipt_member_verified_on_disk(
                    item.get("path"), item.get("sha256"), resolved_root
                )
                if norm_rel:
                    owned.add(norm_rel)
        exec_block = rec.get("execution")
        if isinstance(exec_block, dict):
            norm_script = _receipt_member_verified_on_disk(
                exec_block.get("script_path"), exec_block.get("script_sha256"), resolved_root
            )
            if norm_script:
                owned.add(norm_script)
    return owned


def _is_linked_path(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        st = path.lstat()
        if getattr(st, "st_file_attributes", 0) & 0x400:
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _inspect_canonical_brief(
    resolved_root: Path,
    nested_project_dir: Path | None,
    trusted_wf_root: Path | None,
) -> tuple[Path, Path, str, bool]:
    expected_brief = (
        (nested_project_dir / "design_brief.md")
        if nested_project_dir is not None
        else (resolved_root / ".research" / "design_brief.md")
    )
    expected_rel = expected_brief.relative_to(resolved_root).as_posix()
    cur = resolved_root
    is_linked = _is_linked_path(resolved_root)
    for part in expected_brief.relative_to(resolved_root).parts:
        cur = cur / part
        if _is_linked_path(cur):
            is_linked = True
            break
    resolved_brief = expected_brief.resolve()
    allowed_dir = (
        nested_project_dir.resolve()
        if nested_project_dir is not None
        else (resolved_root / ".research").resolve()
    )
    in_scope = (
        (not is_linked)
        and resolved_brief.is_relative_to(allowed_dir)
        and resolved_brief.is_relative_to(resolved_root)
        and (trusted_wf_root is None or resolved_brief.is_relative_to(trusted_wf_root))
    )
    return expected_brief, resolved_brief, expected_rel, in_scope


def _verify_brief_candidate(
    candidate_brief: Path,
    *,
    rel_path: str,
    recorded_sha: str,
    resolved_root: Path,
    nested_project_dir: Path | None,
    trusted_wf_root: Path | None,
    finding_path: str,
    target_stage: str = "scaffold",
) -> list[dict[str, str]]:
    from research_hub.design_brief import check_design_brief_readiness

    findings: list[dict[str, str]] = []
    rel_obj = Path(rel_path)
    if not rel_obj.is_absolute() and ".." not in rel_obj.parts:
        cur = resolved_root
        for part in rel_obj.parts:
            cur = cur / part
            if _is_linked_path(cur):
                return [
                    {
                        "path": f"{finding_path}.path",
                        "message": "referenced design_brief.md escapes allowed workflow root",
                    }
                ]
    if not candidate_brief.is_relative_to(resolved_root) or (
        trusted_wf_root is not None and not candidate_brief.is_relative_to(trusted_wf_root)
    ):
        return [
            {
                "path": f"{finding_path}.path",
                "message": "referenced design_brief.md escapes allowed workflow root",
            }
        ]
    if nested_project_dir is not None:
        research_dir = (resolved_root / ".research").resolve()
        if candidate_brief.is_relative_to(research_dir) and not _strict_project_member(
            candidate_brief, nested_project_dir, resolved_root, rel_obj
        ):
            return [
                {
                    "path": f"{finding_path}.path",
                    "message": "referenced design_brief.md belongs to a different sibling project",
                }
            ]
    if not candidate_brief.exists():
        return [
            {
                "path": finding_path,
                "message": f"referenced design_brief.md is missing on disk: {rel_path}",
            }
        ]
    try:
        readiness = check_design_brief_readiness(candidate_brief, target_stage=target_stage)
    except OSError as exc:
        return [
            {
                "path": finding_path,
                "message": f"referenced design_brief.md is unreadable: {type(exc).__name__}",
            }
        ]
    if not readiness["ready_for_downstream"]:
        findings.append(
            {
                "path": finding_path,
                "message": (
                    "referenced design_brief.md is not ready for downstream "
                    f"execution ({'; '.join(readiness['blocking_reasons'])})"
                ),
            }
        )
    if recorded_sha and readiness["sha256"] and recorded_sha != readiness["sha256"]:
        findings.append(
            {
                "path": f"{finding_path}.sha256",
                "message": "referenced design_brief.md sha256 does not match disk contents",
            }
        )
    return findings


def validate_state_document(
    document: dict[str, Any],
    *,
    state_path: str | Path | None = None,
) -> list[dict[str, str]]:
    """Return stable validation findings for a v1.0 or v1.1 document."""

    if not isinstance(document, dict):
        return [{"path": "$", "message": "workflow state must be an object"}]
    if state_path is not None and _state_path_is_linked(state_path):
        return [
            {
                "path": "$",
                "message": "workflow state path or project directory must not be a symlink or escape its workspace",
            }
        ]
    version = str(document.get("schema_version", ""))
    if version == "1.0":
        required = {
            "schema_version",
            "workflow_id",
            "current_stage",
            "status",
            "actions",
            "decisions",
            "artifacts",
            "pending_action",
            "updated_at",
        }
        missing = sorted(required - set(document))
        if missing:
            return [{"path": "$", "message": "missing legacy fields: " + ", ".join(missing)}]
        if document.get("status") in {"completed", "cancelled"} and document.get("pending_action") is not None:
            return [{"path": "$.pending_action", "message": "terminal legacy state must not have a pending action"}]
        return []
    try:
        validator = Draft202012Validator(
            _load_schema(version), format_checker=FormatChecker()
        )
    except WorkflowContractError as exc:
        return [{"path": "$.schema_version", "message": str(exc)}]
    findings: list[dict[str, str]] = []
    for error in sorted(
        validator.iter_errors(document),
        key=lambda item: tuple(str(part) for part in item.path),
    ):
        path = "$" + "".join(
            f"[{part}]" if isinstance(part, int) else f".{part}" for part in error.path
        )
        findings.append({"path": path, "message": error.message})
    configured_wf_root = os.environ.get("RESEARCH_HUB_WORKFLOW_ROOT")
    wf_root_linked = bool(configured_wf_root and _raw_path_is_linked(configured_wf_root))
    trusted_wf_root = (
        Path(configured_wf_root).expanduser().resolve()
        if configured_wf_root and not wf_root_linked
        else None
    )
    if wf_root_linked and state_path is not None and document.get("status") not in {"cancelled", "declined"}:
        findings.append(
            {
                "path": "$",
                "message": "RESEARCH_HUB_WORKFLOW_ROOT must not traverse a symlink or junction",
            }
        )
        return findings
    pending_pa = document.get("pending_action")
    requires_confirmatory_gate = (
        isinstance(pending_pa, dict) and pending_pa.get("gate") == "experiment_authorization"
    )
    if not findings and (
        document.get("current_stage") in {"execute", "write", "release"}
        or requires_confirmatory_gate
    ):
        decisions = document.get("decisions") or []
        actions = document.get("actions") or []
        attempt_history = document.get("attempt_history") or []
        evidence_refs = document.get("evidence_packet_refs") or []
        artifacts = document.get("artifacts") or []
        brief_target_stage = "confirmatory" if requires_confirmatory_gate else "scaffold"
        post_design_artifacts = [
            a
            for a in artifacts
            if isinstance(a, dict)
            and not _is_design_brief_path(str(a.get("path") or ""))
            and str(a.get("stage") or "").strip().lower() in _POST_DESIGN_ARTIFACT_STAGES
        ]
        def _disk_ref_verified(raw_ref: str) -> bool:
            ref_str = raw_ref.strip()
            if not ref_str:
                return False
            rel_obj = Path(ref_str)
            if rel_obj.is_absolute() or ".." in rel_obj.parts:
                return False
            if state_path is None or document.get("status") in {"cancelled", "declined"}:
                return True
            if wf_root_linked:
                return False
            r_root, n_dir, _n_pid = _derive_workflow_roots(state_path)
            if _rel_traverses_link(r_root, rel_obj):
                return False
            r_res = (r_root / ".research").resolve()
            cand = (r_root / rel_obj).resolve()
            if (
                not cand.is_relative_to(r_root)
                or (trusted_wf_root is not None and not cand.is_relative_to(trusted_wf_root))
                or not cand.is_file()
            ):
                return False
            if n_dir is not None and not _strict_project_member(cand, n_dir, r_root, rel_obj):
                if cand.is_relative_to(r_res):
                    return False
                owned_paths = _nested_project_owned_paths(
                    n_dir, r_root, trusted_wf_root=trusted_wf_root
                )
                if cand.relative_to(r_root).as_posix() not in owned_paths:
                    return False
            return True

        if document.get("current_stage") in {"write", "release"}:
            active_accepts: dict[str, dict[str, Any]] = {}
            for dec in decisions:
                if not isinstance(dec, dict):
                    continue
                dec_aid = str(dec.get("action_id") or dec.get("action_hash") or "")
                out = dec.get("outcome")
                if out == "accept":
                    active_accepts[dec_aid] = dec
                elif out in {"revise", "decline", "cancel"}:
                    active_accepts.pop(dec_aid, None)
            allowed_accept_gates = (
                {"experiment_authorization", "semantic_revision"}
                if document.get("current_stage") == "write"
                else {"semantic_revision", "release_authorization"}
            )
            accepted_non_scope_decisions = [
                d
                for d in active_accepts.values()
                if str(d.get("gate") or "") in allowed_accept_gates
            ]
            allowed_action_stages = (
                {"execute"}
                if document.get("current_stage") == "write"
                else {"execute", "write", "release"}
            )
            action_stage_by_hash = {
                str(a.get("action_hash")): str(a.get("stage") or "").strip().lower()
                for a in actions
                if isinstance(a, dict) and a.get("action_hash")
            }
            successful_actions = [
                a
                for a in actions
                if isinstance(a, dict)
                and str(a.get("stage") or "").strip().lower() in allowed_action_stages
                and any(
                    isinstance(att, dict)
                    and att.get("status") == "success"
                    and any(_disk_ref_verified(str(o)) for o in (att.get("outputs") or []))
                    for att in (a.get("attempts") or [])
                )
            ]
            successful_attempts = [
                att
                for att in attempt_history
                if isinstance(att, dict)
                and att.get("status") == "success"
                and action_stage_by_hash.get(str(att.get("action_hash") or "")) in allowed_action_stages
                and any(_disk_ref_verified(str(r)) for r in (att.get("evidence_refs") or []) if isinstance(r, str))
            ]
            eligible_stage_artifacts = (
                [
                    a
                    for a in post_design_artifacts
                    if str(a.get("stage") or "").strip().lower() == "execute"
                ]
                if document.get("current_stage") == "write"
                else post_design_artifacts
            )
            verified_json_refs = [
                ref
                for ref in evidence_refs
                if isinstance(ref, str) and ref.strip().lower().endswith(".json")
            ]
            has_grounding = bool(
                accepted_non_scope_decisions
                or successful_actions
                or successful_attempts
                or verified_json_refs
                or eligible_stage_artifacts
            )
            missing_msg = (
                f"stage '{document['current_stage']}' requires verified execution/review evidence "
                "(accepted non-scope decision, successful action/attempt, verified JSON packet, or post-design artifact)"
            )
        elif document.get("current_stage") == "execute":
            verified_exec_refs = [
                ref
                for ref in evidence_refs
                if isinstance(ref, str)
                and (
                    _disk_ref_verified(ref)
                    if state_path is not None
                    else (
                        bool(ref.strip())
                        and not Path(ref.strip()).is_absolute()
                        and ".." not in Path(ref.strip()).parts
                    )
                )
            ]
            has_grounding = bool(
                decisions or actions or attempt_history or verified_exec_refs or post_design_artifacts
            )
            missing_msg = (
                f"stage '{document['current_stage']}' cannot rely solely on design_brief.md; "
                "record a human decision, action, evidence packet, or post-design artifact"
            )
        else:
            has_grounding = True
            missing_msg = ""
        if not has_grounding:
            findings.append({"path": "$.current_stage", "message": missing_msg})
        for idx, artifact in enumerate(artifacts):
            if not isinstance(artifact, dict):
                continue
            rel_path = str(artifact.get("path") or "").strip()
            stage_name = str(artifact.get("stage") or "").strip().lower()
            if not (_is_design_brief_path(rel_path) or stage_name in _POST_DESIGN_ARTIFACT_STAGES):
                continue
            rel_obj = Path(rel_path)
            if rel_obj.is_absolute() or ".." in rel_obj.parts:
                findings.append(
                    {
                        "path": f"$.artifacts[{idx}].path",
                        "message": "referenced artifact path must stay inside the workflow project root",
                    }
                )
        if state_path is not None and document.get("status") not in {"cancelled", "declined"}:
            if _state_path_is_linked(state_path):
                findings.append(
                    {
                        "path": "$",
                        "message": "workflow state path or project directory must not be a symlink or escape its workspace",
                    }
                )
            else:
                resolved_root, nested_project_dir, _nested_pid = _derive_workflow_roots(state_path)
                expected_brief, canonical_brief, expected_rel, brief_in_scope = _inspect_canonical_brief(
                    resolved_root, nested_project_dir, trusted_wf_root
                )
                checked_canonical_brief = False
                research_root = (resolved_root / ".research").resolve()
                nested_owned_cache: set[str] | None = None

                def _get_nested_owned() -> set[str]:
                    nonlocal nested_owned_cache
                    if nested_owned_cache is None:
                        nested_owned_cache = (
                            _nested_project_owned_paths(
                                nested_project_dir, resolved_root, trusted_wf_root=trusted_wf_root
                            )
                            if nested_project_dir is not None
                            else set()
                        )
                    return nested_owned_cache

                for idx, artifact in enumerate(artifacts):
                    if not isinstance(artifact, dict):
                        continue
                    rel_path = str(artifact.get("path") or "").strip()
                    stage_name = str(artifact.get("stage") or "").strip().lower()
                    is_brief = _is_design_brief_path(rel_path)
                    is_post_design = (not is_brief) and (stage_name in _POST_DESIGN_ARTIFACT_STAGES)
                    if not (is_brief or is_post_design):
                        continue
                    rel_obj = Path(rel_path)
                    if rel_obj.is_absolute() or ".." in rel_obj.parts:
                        continue
                    candidate = (resolved_root / rel_obj).resolve()
                    if is_brief:
                        if (
                            brief_in_scope
                            and candidate == canonical_brief
                            and (
                                nested_project_dir is None
                                or _strict_project_member(candidate, nested_project_dir, resolved_root, rel_obj)
                            )
                        ):
                            checked_canonical_brief = True
                        elif nested_project_dir is not None:
                            findings.append(
                                {
                                    "path": f"$.artifacts[{idx}].path",
                                    "message": "nested workflow brief must reference this project's canonical design_brief.md",
                                }
                            )
                            continue
                        findings.extend(
                            _verify_brief_candidate(
                                candidate,
                                rel_path=rel_path,
                                recorded_sha=str(artifact.get("sha256") or "").strip().lower(),
                                resolved_root=resolved_root,
                                nested_project_dir=nested_project_dir,
                                trusted_wf_root=trusted_wf_root,
                                finding_path=f"$.artifacts[{idx}]",
                                target_stage=brief_target_stage,
                            )
                        )
                        continue
                    if _rel_traverses_link(resolved_root, rel_obj) or not candidate.is_relative_to(resolved_root) or (
                        trusted_wf_root is not None and not candidate.is_relative_to(trusted_wf_root)
                    ):
                        findings.append(
                            {
                                "path": f"$.artifacts[{idx}].path",
                                "message": "referenced post-design artifact escapes allowed workflow root",
                            }
                        )
                        continue
                    if nested_project_dir is not None and not _strict_project_member(
                        candidate, nested_project_dir, resolved_root, rel_obj
                    ):
                        if candidate.is_relative_to(research_root):
                            findings.append(
                                {
                                    "path": f"$.artifacts[{idx}].path",
                                    "message": "nested workflow artifact inside .research/ must belong to the selected project",
                                }
                            )
                            continue
                        rel_norm = candidate.relative_to(resolved_root).as_posix()
                        if rel_norm not in _get_nested_owned():
                            findings.append(
                                {
                                    "path": f"$.artifacts[{idx}].path",
                                    "message": "nested workflow artifact outside project directory is not linked to the selected project's runs",
                                }
                            )
                            continue
                    if not candidate.is_file():
                        findings.append(
                            {
                                "path": f"$.artifacts[{idx}]",
                                "message": f"referenced post-design artifact is missing on disk: {rel_path}",
                            }
                        )
                        continue
                    recorded_sha = str(artifact.get("sha256") or "").strip().lower()
                    if recorded_sha:
                        try:
                            actual_sha = hashlib.sha256(candidate.read_bytes()).hexdigest().lower()
                        except OSError as exc:
                            findings.append(
                                {
                                    "path": f"$.artifacts[{idx}]",
                                    "message": f"referenced post-design artifact is unreadable: {type(exc).__name__}",
                                }
                            )
                            continue
                        if recorded_sha != actual_sha:
                            findings.append(
                                {
                                    "path": f"$.artifacts[{idx}].sha256",
                                    "message": f"referenced post-design artifact sha256 mismatch: {rel_path}",
                                }
                            )
                if not checked_canonical_brief:
                    if _is_linked_path(expected_brief) or (
                        (expected_brief.exists() or canonical_brief.exists()) and not brief_in_scope
                    ):
                        findings.append(
                            {
                                "path": "$.current_stage",
                                "message": "referenced design_brief.md escapes allowed workflow root",
                            }
                        )
                    elif brief_in_scope and canonical_brief.exists():
                        findings.extend(
                            _verify_brief_candidate(
                                canonical_brief,
                                rel_path=expected_rel,
                                recorded_sha="",
                                resolved_root=resolved_root,
                                nested_project_dir=nested_project_dir,
                                trusted_wf_root=trusted_wf_root,
                                finding_path="$.current_stage",
                                target_stage=brief_target_stage,
                            )
                        )
                    elif requires_confirmatory_gate:
                        findings.append(
                            {
                                "path": "$.pending_action.gate",
                                "message": "experiment_authorization requires an existing canonical design_brief.md verified at confirmatory readiness",
                            }
                        )
                if requires_confirmatory_gate and brief_in_scope and canonical_brief.is_file():
                    try:
                        actual_brief_sha = hashlib.sha256(canonical_brief.read_bytes()).hexdigest().lower()
                    except OSError as exc:
                        findings.append(
                            {
                                "path": "$.current_stage",
                                "message": f"canonical design_brief.md is unreadable: {type(exc).__name__}",
                            }
                        )
                        actual_brief_sha = ""
                    bound_sha = str(
                        (pending_pa.get("resource_bounds") or {}).get("design_brief_sha256") or ""
                    ).strip().lower()
                    if actual_brief_sha and (not bound_sha or bound_sha != actual_brief_sha):
                        findings.append(
                            {
                                "path": "$.pending_action.resource_bounds.design_brief_sha256",
                                "message": "experiment_authorization pending_action brief sha256 does not match current design_brief.md",
                            }
                        )
                    in_hashes = [str(h).strip().lower() for h in (pending_pa.get("input_hashes") or [])]
                    if not bound_sha or bound_sha not in in_hashes:
                        findings.append(
                            {
                                "path": "$.pending_action.input_hashes",
                                "message": "experiment_authorization pending_action input_hashes must include bound design_brief sha256",
                            }
                        )
            for idx, ref in enumerate(evidence_refs):
                if not isinstance(ref, str):
                    continue
                ref_str = ref.strip()
                ref_obj = Path(ref_str)
                is_json_ref = ref_str.lower().endswith(".json")
                if not is_json_ref:
                    has_bad_scope = (
                        not ref_str
                        or ref_obj.is_absolute()
                        or ".." in ref_obj.parts
                        or _rel_traverses_link(resolved_root, ref_obj)
                    )
                    probe_ok = False
                    if not has_bad_scope:
                        probe_cand = (resolved_root / ref_obj).resolve()
                        if (
                            not probe_cand.is_relative_to(resolved_root)
                            or (trusted_wf_root is not None and not probe_cand.is_relative_to(trusted_wf_root))
                            or (
                                nested_project_dir is not None
                                and not _strict_project_member(probe_cand, nested_project_dir, resolved_root, ref_obj)
                                and probe_cand.is_relative_to(research_root)
                            )
                        ):
                            has_bad_scope = True
                        else:
                            probe_ok = probe_cand.is_file()
                    if has_bad_scope:
                        findings.append(
                            {
                                "path": f"$.evidence_packet_refs[{idx}]",
                                "message": f"evidence packet path must stay inside workflow root: {ref_str}",
                            }
                        )
                        continue
                    if probe_ok:
                        is_json_ref = True
                    elif document.get("current_stage") in {"write", "release"}:
                        findings.append(
                            {
                                "path": f"$.evidence_packet_refs[{idx}]",
                                "message": f"unverified evidence packet reference in {document['current_stage']}: {ref_str}",
                            }
                        )
                        continue
                    else:
                        continue
                if ref_obj.is_absolute() or ".." in ref_obj.parts or _rel_traverses_link(resolved_root, ref_obj):
                    findings.append(
                        {
                            "path": f"$.evidence_packet_refs[{idx}]",
                            "message": f"evidence packet path must stay inside workflow root: {ref_str}",
                        }
                    )
                    continue
                packet_path = (resolved_root / ref_obj).resolve()
                if not packet_path.is_relative_to(resolved_root) or (
                    trusted_wf_root is not None and not packet_path.is_relative_to(trusted_wf_root)
                ):
                    findings.append(
                        {
                            "path": f"$.evidence_packet_refs[{idx}]",
                            "message": f"evidence packet path escapes workflow root: {ref_str}",
                        }
                    )
                    continue
                if nested_project_dir is not None and not _strict_project_member(
                    packet_path, nested_project_dir, resolved_root, ref_obj
                ):
                    if packet_path.is_relative_to(research_root):
                        findings.append(
                            {
                                "path": f"$.evidence_packet_refs[{idx}]",
                                "message": f"evidence packet inside .research/ must belong to the selected project: {ref_str}",
                            }
                        )
                        continue
                    rel_packet = packet_path.relative_to(resolved_root).as_posix()
                    if rel_packet not in _get_nested_owned():
                        findings.append(
                            {
                                "path": f"$.evidence_packet_refs[{idx}]",
                                "message": f"evidence packet outside project directory is not linked to the selected project: {ref_str}",
                            }
                        )
                        continue
                if not packet_path.is_file():
                    findings.append(
                        {
                            "path": f"$.evidence_packet_refs[{idx}]",
                            "message": f"referenced evidence packet is missing on disk: {ref_str}",
                        }
                    )
                    continue
                try:
                    packet_data = json.loads(packet_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                    findings.append(
                        {
                            "path": f"$.evidence_packet_refs[{idx}]",
                            "message": f"referenced evidence packet is invalid JSON: {type(exc).__name__}",
                        }
                    )
                    continue
                from research_hub.evidence_harness import validate_evidence_packet

                for pkt_err in validate_evidence_packet(packet_data):
                    findings.append(
                        {
                            "path": f"$.evidence_packet_refs[{idx}]",
                            "message": f"evidence packet validation failed ({pkt_err.get('path', '$')}): {pkt_err.get('message', '')}",
                        }
                    )
    return findings


def load_state(path: str | Path) -> dict[str, Any]:
    if _state_path_is_linked(path):
        raise WorkflowContractError(
            "workflow state path or project directory must not be a symlink or escape its workspace"
        )
    candidate = Path(path).expanduser().resolve()
    try:
        value = yaml.safe_load(candidate.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise WorkflowContractError(f"cannot read workflow state {candidate}: {exc}") from exc
    if not isinstance(value, dict):
        raise WorkflowContractError(f"workflow state must be an object: {candidate}")
    return value


def _atomic_write_yaml(path: Path, document: dict[str, Any]) -> None:
    """Replace a state file atomically without losing the prior bytes on error."""

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            yaml.safe_dump(document, handle, allow_unicode=True, sort_keys=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def harness_status(policy_path: str | Path | None = None) -> dict[str, Any]:
    """Inspect the optional public harness without turning it into a dependency."""

    configured = str(policy_path or os.environ.get(POLICY_ENV, "")).strip()
    try:
        module = importlib.import_module("agent_collab_harness")
    except ImportError:
        return {
            "status": "misconfigured" if configured else "unavailable",
            "available": False,
            "configured": bool(configured),
            "version": None,
            "policy_path": configured or None,
            "message": (
                "agent-collab-harness is configured but not installed"
                if configured
                else "optional agent-collab-harness is not installed"
            ),
        }

    result: dict[str, Any] = {
        "status": "available",
        "available": True,
        "configured": bool(configured),
        "version": getattr(module, "__version__", "unknown"),
        "policy_path": configured or None,
        "message": "optional harness is available",
    }
    if configured:
        try:
            io_module = importlib.import_module("agent_collab_harness.io")
            policy = io_module.load_json_object(Path(configured).expanduser())
            module.validate_policy(policy)
        except Exception as exc:
            result.update(status="misconfigured", message=f"configured policy is invalid: {exc}")
    return result


def _policy_hash(policy_path: str | Path | None) -> str | None:
    if not policy_path:
        return None
    status = harness_status(policy_path)
    if status["status"] != "available":
        raise WorkflowContractError(status["message"])
    try:
        io_module = importlib.import_module("agent_collab_harness.io")
        policy = io_module.load_json_object(Path(policy_path).expanduser())
    except Exception as exc:
        raise WorkflowContractError(f"cannot read configured policy: {exc}") from exc
    return _canonical_hash(policy)


def _action_hash(action: dict[str, Any]) -> str:
    """Bind identity to the complete action envelope, including its payload."""

    return _canonical_hash(
        {key: value for key, value in action.items() if key not in {"action_hash", "prepared_at"}}
    )


def _lower_hash(value: Any) -> Any:
    if isinstance(value, str):
        return value.lower()
    if isinstance(value, list):
        return [item.lower() if isinstance(item, str) else item for item in value]
    return value


def _normalize_legacy_hash_fields(document: dict[str, Any]) -> None:
    """Normalize only schema-defined hash fields; preserve opaque identifiers."""

    for action in document.get("actions", []):
        action["input_hashes"] = _lower_hash(action.get("input_hashes", []))
    pending = document.get("pending_action")
    if isinstance(pending, dict):
        pending["input_hashes"] = _lower_hash(pending.get("input_hashes", []))
        pending["parameters_hash"] = _lower_hash(pending.get("parameters_hash"))
    for decision in document.get("decisions", []):
        for field in ("parameters_hash", "preview_hash"):
            if field in decision and decision[field] is not None:
                decision[field] = _lower_hash(decision[field])
    for artifact in document.get("artifacts", []):
        artifact["sha256"] = _lower_hash(artifact.get("sha256"))


def _require_valid(document: dict[str, Any], *, state_path: str | Path | None = None) -> None:
    findings = validate_state_document(document, state_path=state_path)
    if findings:
        first = findings[0]
        raise WorkflowContractError(f"invalid workflow state at {first['path']}: {first['message']}")


def initialize_workflow(
    project_root: str | Path,
    *,
    workflow_id: str | None = None,
    state_path: str | Path | None = None,
    policy_path: str | Path | None = None,
    checkpoint_ref: str | Path | None = None,
) -> dict[str, Any]:
    if _raw_path_is_linked(project_root):
        raise WorkflowContractError(
            "workflow state path or project directory must not be a symlink or escape its workspace"
        )
    raw_root_p = Path(project_root).expanduser()
    root = raw_root_p.resolve()
    raw_state_path = str(state_path).strip() if state_path is not None else ""
    raw_dest = (
        Path(raw_state_path).expanduser() if raw_state_path else (raw_root_p / DEFAULT_STATE_PATH)
    )
    if _state_path_is_linked(raw_dest):
        raise WorkflowContractError(
            "workflow state path or project directory must not be a symlink or escape its workspace"
        )
    destination = raw_dest.resolve()
    if _state_path_is_linked(destination):
        raise WorkflowContractError(
            "workflow state path or project directory must not be a symlink or escape its workspace"
        )
    if not raw_state_path and not destination.is_relative_to(root):
        raise WorkflowContractError("default workflow state path escapes project_root")
    with file_lock(destination):
        if destination.exists():
            raise WorkflowContractError(f"workflow state already exists: {destination}")
        configured_policy = policy_path or os.environ.get(POLICY_ENV)
        configured_checkpoint = checkpoint_ref or os.environ.get(CHECKPOINT_ENV)
        now = _now()
        document: dict[str, Any] = {
            "schema_version": CURRENT_SCHEMA_VERSION,
            "workflow_id": workflow_id or f"wf-{uuid.uuid4().hex[:16]}",
            "current_stage": "orient",
            "status": "running",
            "updated_at": now,
            "trace_id": uuid.uuid4().hex,
            "correlation_id": uuid.uuid4().hex,
            "policy_checkpoint_ref": str(configured_checkpoint) if configured_checkpoint else None,
            "policy_hash": _policy_hash(configured_policy),
            "evidence_packet_refs": [],
            "actions": [],
            "decisions": [],
            "artifacts": [],
            "attempt_history": [],
            "pending_action": None,
            "pending_external_action": None,
            "external_write_ledger": [],
            "recovery_status": "clean",
            "migration_history": [],
            "blocker": None,
        }
        _require_valid(document)
        _atomic_write_yaml(destination, document)
        return {"ok": True, "state_path": str(destination), "state": document}


def workflow_status(path: str | Path) -> dict[str, Any]:
    if _state_path_is_linked(path):
        return {
            "ok": False,
            "state_path": str(Path(os.path.abspath(Path(path).expanduser()))),
            "schema_version": None,
            "migration_required": False,
            "workflow_id": None,
            "current_stage": None,
            "status": "invalid",
            "recovery_status": "invalid",
            "pending_action": None,
            "pending_external_action": None,
            "findings": [
                {
                    "path": "$",
                    "message": "workflow state path or project directory must not be a symlink or escape its workspace",
                }
            ],
        }
    document = load_state(path)
    findings = validate_state_document(document, state_path=path)
    return {
        "ok": not findings,
        "state_path": str(Path(path).expanduser().resolve()),
        "schema_version": document.get("schema_version"),
        "migration_required": document.get("schema_version") != CURRENT_SCHEMA_VERSION,
        "workflow_id": document.get("workflow_id"),
        "current_stage": document.get("current_stage"),
        "status": document.get("status"),
        "recovery_status": document.get("recovery_status", "legacy"),
        "pending_action": document.get("pending_action"),
        "pending_external_action": document.get("pending_external_action"),
        "findings": findings,
    }


def validate_workflow(path: str | Path) -> dict[str, Any]:
    if _state_path_is_linked(path):
        return {
            "ok": False,
            "state_path": str(Path(os.path.abspath(Path(path).expanduser()))),
            "schema_version": None,
            "findings": [
                {
                    "path": "$",
                    "message": "workflow state path or project directory must not be a symlink or escape its workspace",
                }
            ],
        }
    document = load_state(path)
    findings = validate_state_document(document, state_path=path)
    return {
        "ok": not findings,
        "state_path": str(Path(path).expanduser().resolve()),
        "schema_version": document.get("schema_version"),
        "findings": findings,
    }


_ALLOWED_GATES = frozenset(
    {
        "scope_commitment",
        "external_write",
        "experiment_authorization",
        "semantic_revision",
        "release_authorization",
    }
)


def prepare_gated_action(
    path: str | Path,
    action: dict[str, Any],
    *,
    gate: str,
) -> dict[str, Any]:
    """Persist a fresh human-gated ``pending_action`` bound by its complete envelope hash."""

    if gate not in _ALLOWED_GATES:
        raise WorkflowContractError(f"unsupported gate for pending_action: {gate}")
    if _state_path_is_linked(path):
        raise WorkflowContractError(
            "workflow state path or project directory must not be a symlink or escape its workspace"
        )
    destination = Path(path).expanduser().resolve()
    with file_lock(destination):
        document = load_state(destination)
        _require_valid(document, state_path=destination)
        if document["schema_version"] != CURRENT_SCHEMA_VERSION:
            raise WorkflowContractError("migrate workflow state to 1.1 before preparing actions")
        if document["status"] in TERMINAL_STATUSES:
            raise WorkflowContractError(
                f"cannot prepare a gated action for terminal workflow: {document['status']}"
            )
        envelope = {**deepcopy(action), "gate": gate}
        raw_candidate_files = envelope.pop("candidate_files", None)
        envelope.setdefault("retry_count", 0)
        envelope.setdefault("max_retries", 1)
        envelope.setdefault("resource_bounds", {})
        if gate == "experiment_authorization":
            resolved_root, nested_project_dir, _ = _derive_workflow_roots(destination)
            configured_wf_root = os.environ.get("RESEARCH_HUB_WORKFLOW_ROOT")
            trusted_wf_root = (
                Path(configured_wf_root).expanduser().resolve()
                if configured_wf_root
                else None
            )
            _expected_brief, canonical_brief, _expected_rel, brief_in_scope = _inspect_canonical_brief(
                resolved_root, nested_project_dir, trusted_wf_root
            )
            if not brief_in_scope:
                raise WorkflowContractError(
                    "experiment_authorization requires an in-scope canonical design_brief.md"
                )
            if canonical_brief.is_file():
                brief_sha = hashlib.sha256(canonical_brief.read_bytes()).hexdigest().lower()
                prev_brief_sha = str(
                    (action.get("resource_bounds") or {}).get("design_brief_sha256") or ""
                ).strip().lower()
                bounds = dict(envelope.get("resource_bounds") or {})
                bounds["design_brief_sha256"] = brief_sha
                envelope["resource_bounds"] = bounds
                in_hashes = [
                    h
                    for h in list(envelope.get("input_hashes") or [])
                    if not prev_brief_sha or prev_brief_sha == brief_sha or str(h).strip().lower() != prev_brief_sha
                ]
                if brief_sha not in [str(h).strip().lower() for h in in_hashes]:
                    in_hashes.append(brief_sha)
                envelope["input_hashes"] = in_hashes
        elif gate == "release_authorization":
            if document.get("current_stage") != "release":
                raise WorkflowContractError("release_authorization requires current_stage == 'release'")
            resolved_root, nested_project_dir, _ = _derive_workflow_roots(destination)
            configured_wf_root = os.environ.get("RESEARCH_HUB_WORKFLOW_ROOT")
            if configured_wf_root and _raw_path_is_linked(configured_wf_root):
                raise WorkflowContractError(
                    "RESEARCH_HUB_WORKFLOW_ROOT must not traverse a symlink or junction"
                )
            trusted_wf_root = (
                Path(configured_wf_root).expanduser().resolve()
                if configured_wf_root
                else None
            )
            in_hashes = [
                str(h).strip().lower()
                for h in list(envelope.get("input_hashes") or [])
                if isinstance(h, str) and str(h).strip()
            ]
            if raw_candidate_files is not None:
                if not isinstance(raw_candidate_files, (list, tuple)):
                    raise WorkflowContractError("candidate_files must be a list of workspace-relative file paths")
                manifest_map: dict[str, str] = {}
                research_root = (resolved_root / ".research").resolve()
                for raw_cand in raw_candidate_files:
                    if (
                        not isinstance(raw_cand, str)
                        or not raw_cand.strip()
                        or raw_cand != raw_cand.strip()
                        or any(ch in raw_cand for ch in ("\r", "\n", "\x00"))
                    ):
                        raise WorkflowContractError(
                            f"release_authorization candidate_file {raw_cand!r} must be a trimmed non-empty relative path"
                        )
                    cand_obj = Path(raw_cand)
                    if (
                        cand_obj.is_absolute()
                        or cand_obj.anchor
                        or ".." in cand_obj.parts
                        or _rel_traverses_link(resolved_root, cand_obj)
                    ):
                        raise WorkflowContractError(
                            f"release_authorization candidate_file {raw_cand!r} must stay safely inside workflow root without symlinks"
                        )
                    try:
                        cand = (resolved_root / cand_obj).resolve()
                    except OSError as exc:
                        raise WorkflowContractError(
                            f"release_authorization candidate_file {raw_cand!r} cannot be resolved: {type(exc).__name__}"
                        ) from exc
                    if (
                        not cand.is_relative_to(resolved_root)
                        or (trusted_wf_root is not None and not cand.is_relative_to(trusted_wf_root))
                        or cand != (resolved_root / cand_obj)
                    ):
                        raise WorkflowContractError(
                            f"release_authorization candidate_file {raw_cand!r} escapes workflow root or traverses a symlink"
                        )
                    if nested_project_dir is not None and cand.is_relative_to(research_root):
                        if not _strict_project_member(cand, nested_project_dir, resolved_root, cand_obj):
                            raise WorkflowContractError(
                                f"release_authorization candidate_file {raw_cand!r} inside .research/ must belong to the selected project"
                            )
                    if not cand.is_file():
                        raise WorkflowContractError(
                            f"release_authorization candidate_file {raw_cand!r} does not exist as a file"
                        )
                    cand_sha = hashlib.sha256(cand.read_bytes()).hexdigest().lower()
                    rel_posix = cand.relative_to(resolved_root).as_posix()
                    manifest_map[rel_posix] = cand_sha
                    if cand_sha not in in_hashes:
                        in_hashes.append(cand_sha)
                if manifest_map:
                    sorted_manifest = dict(sorted(manifest_map.items()))
                    manifest_sha = _canonical_hash(sorted_manifest)
                    bounds = dict(envelope.get("resource_bounds") or {})
                    bounds["candidate_manifest_sha256"] = manifest_sha
                    bounds["candidate_manifest_json"] = json.dumps(
                        sorted_manifest, sort_keys=True, separators=(",", ":")
                    )
                    envelope["resource_bounds"] = bounds
                    cur_param = str(envelope.get("parameters_hash") or "").strip().lower()
                    if not cur_param or cur_param == ("0" * 64):
                        envelope["parameters_hash"] = manifest_sha
            envelope["input_hashes"] = in_hashes
            params_hash = str(envelope.get("parameters_hash") or "").strip().lower()
            envelope["parameters_hash"] = params_hash
            if not in_hashes or not params_hash or params_hash == ("0" * 64):
                raise WorkflowContractError(
                    "release_authorization requires verified candidate input_hashes and non-zero candidate parameters_hash"
                )
        expected_hash = _pending_envelope_hash(envelope)
        if action.get("action_hash") and action["action_hash"] != expected_hash:
            raise WorkflowContractError(
                "provided gated action hash does not bind the complete action payload"
            )
        envelope["action_hash"] = expected_hash
        document.update(
            pending_action=envelope,
            status="waiting_for_human",
            blocker=None,
            updated_at=_now(),
        )
        _require_valid(document, state_path=destination)
        _atomic_write_yaml(destination, document)
    return {"ok": True, "action_hash": expected_hash, "state": document}


def decide_workflow(
    path: str | Path,
    *,
    outcome: str,
    actor: str,
    rationale: str,
    action_hash: str,
    _local_confirmation: object | None = None,
) -> dict[str, Any]:
    if _state_path_is_linked(path):
        raise WorkflowContractError(
            "workflow state path or project directory must not be a symlink or escape its workspace"
        )
    destination = Path(path).expanduser().resolve()
    with file_lock(destination):
        document = load_state(destination)
        _require_valid(document, state_path=None)
        if document["schema_version"] != CURRENT_SCHEMA_VERSION:
            raise WorkflowContractError("migrate workflow state to 1.1 before recording decisions")
        if document["status"] in TERMINAL_STATUSES:
            raise WorkflowContractError(f"cannot decide a terminal workflow: {document['status']}")
        pending = document.get("pending_action")
        if not isinstance(pending, dict) or not pending.get("gate"):
            raise WorkflowContractError("no gated pending action is waiting for a decision")
        expected_hash = pending["action_hash"]
        if action_hash != expected_hash:
            raise WorkflowContractError("decision action hash does not match the pending action")
        envelope_hash = _pending_envelope_hash(pending)
        if outcome == "accept" and expected_hash != envelope_hash:
            raise WorkflowContractError(
                "pending action envelope hash mismatch; re-prepare gated action before accepting"
            )
        if outcome not in {"accept", "decline", "revise", "cancel"}:
            raise WorkflowContractError(f"unsupported decision outcome: {outcome}")
        if not isinstance(actor, str) or not actor.startswith("human:") or not actor.removeprefix("human:").strip():
            raise WorkflowContractError("decision actor must use a non-empty human: namespace")
        authorization_source = "direct_human_stop"
        if outcome == "accept":
            _require_valid(document, state_path=destination)
            if pending["gate"] == "release_authorization":
                _verify_release_authorization_candidates(pending, state_path=destination)
            policy_decision, checkpoint, _ = _evaluate_configured_policy_and_checkpoint(document)
            checkpoint_decision = None
            if policy_decision and policy_decision["decision"] == "continue" and checkpoint:
                task = _checkpoint_task(checkpoint)
                for candidate in reversed(task["decisions"]):
                    if (
                        candidate.get("gate") == pending["gate"]
                        and candidate.get("decision") == "approve"
                        and candidate.get("affected_action_hash") == expected_hash
                    ):
                        checkpoint_decision = candidate
                        break
            if checkpoint_decision is not None:
                actor = checkpoint_decision["actor"]
                rationale = checkpoint_decision["rationale"]
                authorization_source = "policy_checkpoint"
            elif _local_confirmation is _LOCAL_TTY_CONFIRMATION:
                authorization_source = "local_tty"
            else:
                raise WorkflowContractError(
                    "accept requires a verified policy checkpoint or exact local TTY confirmation"
                )
        decision = {
            "action_id": pending["action_id"],
            "action_hash": expected_hash,
            "preview_hash": envelope_hash,
            "gate": pending["gate"],
            "outcome": outcome,
            "scope": list(pending["scope"]),
            "parameters_hash": pending["parameters_hash"],
            "resource_bounds": deepcopy(pending.get("resource_bounds", {})),
            "decided_at": _now(),
            "decided_by": actor,
            "rationale": rationale,
            "authorization_source": authorization_source,
        }
        document["decisions"].append(decision)
        if outcome == "accept":
            document.update(status="running", blocker=None, recovery_status="clean")
        elif outcome in {"cancel", "decline"}:
            target_status = "cancelled" if outcome == "cancel" else "declined"
            pending_ext = document.get("pending_external_action")
            next_recovery = document.get("recovery_status", "clean")
            if isinstance(pending_ext, dict) and pending_ext.get("action_hash"):
                document.setdefault("attempt_history", []).append(
                    {
                        "action_hash": pending_ext["action_hash"],
                        "attempt": 1,
                        "status": "blocked",
                        "recorded_at": _now(),
                        "evidence_refs": [
                            f"unresolved_external_action:{pending_ext.get('action_id', 'unknown')}"
                        ],
                    }
                )
                next_recovery = "reconcile_required"
            document.update(
                status=target_status,
                pending_action=None,
                pending_external_action=None,
                recovery_status=next_recovery,
            )
        else:
            pending_ext = document.get("pending_external_action")
            document.update(
                status="blocked",
                blocker="Human revision requested; replace the pending action before resuming.",
                pending_action=None,
                recovery_status="reconcile_required" if pending_ext else document.get("recovery_status", "clean"),
            )
        document["updated_at"] = _now()
        _require_valid(document, state_path=destination if outcome == "accept" else None)
        _atomic_write_yaml(destination, document)
        return {"ok": outcome == "accept", "decision": decision, "state": document}


def _checkpoint_task(checkpoint: dict[str, Any]) -> dict[str, Any]:
    """Read only after public policy evaluation validates the full envelope."""
    return checkpoint["task"] if checkpoint["schema_version"] == 2 else checkpoint


def _evaluate_configured_policy_and_checkpoint(
    document: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, int]:
    """Return the decision, validated envelope and reserve from the same policy read."""
    checkpoint_ref = document.get("policy_checkpoint_ref")
    policy_path = os.environ.get(POLICY_ENV)
    if not checkpoint_ref and not policy_path and not document.get("policy_hash"):
        return None, None, 0
    if not policy_path:
        raise WorkflowContractError("workflow records a policy but RESEARCH_HUB_AGENT_POLICY is unset")
    status = harness_status(policy_path)
    if status["status"] != "available":
        raise WorkflowContractError(status["message"])
    actual_policy_hash = _policy_hash(policy_path)
    if document.get("policy_hash") and document["policy_hash"] != actual_policy_hash:
        raise WorkflowContractError("configured policy hash differs from workflow state")
    if not checkpoint_ref:
        raise WorkflowContractError("configured policy requires a policy checkpoint reference")
    try:
        module = importlib.import_module("agent_collab_harness")
        io_module = importlib.import_module("agent_collab_harness.io")
        policy = io_module.load_json_object(Path(policy_path).expanduser())
        checkpoint = io_module.load_json_object(Path(checkpoint_ref).expanduser())
        if document.get("policy_hash") and document["policy_hash"] != _canonical_hash(policy):
            raise WorkflowContractError("configured policy changed during evaluation")
        authorization_keys = io_module.load_human_authorization_keys(
            os.environ.get(HUMAN_KEYS_ENV)
        )
        decision = module.evaluate_policy(
            checkpoint,
            policy,
            authorization_keys=authorization_keys,
        )
    except Exception as exc:
        raise WorkflowContractError(f"policy evaluation failed closed: {exc}") from exc
    return decision.to_dict(), checkpoint, policy.get("reviewer_reserve", 0)


def _evaluate_configured_policy(document: dict[str, Any]) -> dict[str, Any] | None:
    decision, _, _ = _evaluate_configured_policy_and_checkpoint(document)
    return decision


def _external_hold(action_hash: str) -> str:
    return f"External action {action_hash} has an unknown outcome. Reconcile it before retrying."


def _unreconciled_history(document: dict[str, Any]) -> bool:
    # A blocked attempt without a matching result is ambiguous, including
    # when the optional evidence_refs list is absent.
    recorded = {item["action_hash"] for item in document["external_write_ledger"]}
    return any(
        entry["status"] == "blocked" and entry["action_hash"] not in recorded
        for entry in document["attempt_history"]
    )


def _idle_parent_allowed(
    decision: dict[str, Any] | None, checkpoint: dict[str, Any] | None, reserve: int,
) -> bool:
    """Use only the envelope and limits from the same successful evaluation."""
    if not (
        checkpoint and checkpoint["schema_version"] == 2
        and decision and decision["schema_version"] == 2
        and decision["decision"] == "continue" and decision["scope"] == "action"
        and decision["checkpoint_required"] is False and decision["reasons"] == []
        and checkpoint["action_kind"] == "execute" and checkpoint["requires_human"] is False
        and checkpoint["task"]["status"] == "running"
        and checkpoint["task"]["active_children"] == 0
    ):
        return False
    if decision["spawn_allowed"] is True:
        return True
    cap = decision["effective_limits"]["max_children_per_parent"]
    return (
        decision["spawn_allowed"] is False and checkpoint["review_required"] is True
        and reserve > 0 and cap - reserve <= checkpoint["task"].get("children_spawned", 0) < cap
    )


def resume_workflow(path: str | Path, *, parent_only: bool = False) -> dict[str, Any]:
    """Resume local workflow state. Executor starts require their own policy check."""
    if _state_path_is_linked(path):
        raise WorkflowContractError(
            "workflow state path or project directory must not be a symlink or escape its workspace"
        )
    destination = Path(path).expanduser().resolve()
    with file_lock(destination):
        document = load_state(destination)
        _require_valid(document, state_path=destination)
        if document["schema_version"] != CURRENT_SCHEMA_VERSION:
            raise WorkflowContractError("migrate workflow state to 1.1 before resuming")
        if document["status"] in TERMINAL_STATUSES:
            return {"ok": False, "resumed": False, "reason": f"terminal:{document['status']}", "state": document}
        unresolved = _unreconciled_history(document)
        clean = document["recovery_status"] in {"clean", "recovered"} and not unresolved
        idle = (
            clean and document["status"] == "running" and document["blocker"] is None
            and document["pending_action"] is None and document["pending_external_action"] is None
        )
        if parent_only:
            decision, checkpoint, reserve = _evaluate_configured_policy_and_checkpoint(document)
            # Read-only, including on success. Never infer recovery authority from blocker text.
            allowed = idle and _idle_parent_allowed(decision, checkpoint, reserve)
            result = {"ok": allowed, "resumed": allowed, "policy_decision": decision, "state": document}
            if not allowed:
                result["reason"] = "parent_resume_blocked"
            return result
        revision = False
        if (
            document["status"] == "blocked"
            and isinstance(document.get("blocker"), str)
            and document["blocker"].startswith("Human revision requested")
        ):
            latest_revision = next(
                (decision for decision in reversed(document["decisions"]) if decision["outcome"] == "revise"),
                None,
            )
            replacement = document.get("pending_action")
            replacement_hash = replacement.get("action_hash") if isinstance(replacement, dict) else None
            if latest_revision is None or not replacement_hash or replacement_hash == latest_revision["action_hash"]:
                return {
                    "ok": False,
                    "resumed": False,
                    "reason": "revision_required",
                    "state": document,
                }
            replacement_envelope = _pending_envelope_hash(replacement) if replacement.get("gate") else None
            if replacement.get("gate") and not any(
                decision["outcome"] == "accept"
                and decision["action_hash"] == replacement_hash
                and decision["action_hash"] == replacement_envelope
                and decision.get("preview_hash") == replacement_envelope
                and decision["gate"] == replacement["gate"]
                and decision["authorization_source"] in {"policy_checkpoint", "local_tty"}
                for decision in document["decisions"]
            ):
                return {
                    "ok": False,
                    "resumed": False,
                    "reason": "replacement_acceptance_required",
                    "state": document,
                }
            revision = True

        policy_decision = _evaluate_configured_policy(document)
        if policy_decision is not None and (
            policy_decision.get("decision") != "continue"
            or policy_decision.get("checkpoint_required") is not False
            or policy_decision.get("spawn_allowed") is not True
        ):
            # Refuse the current attempt without making a transient slice boundary
            # permanent. Only a fresh policy evaluation can allow a later resume.
            advanceable_slice = (
                policy_decision.get("schema_version") == 2
                and policy_decision.get("decision") == "checkpoint"
                and policy_decision.get("scope") == "slice"
                and policy_decision.get("auto_continue") is True
                and policy_decision.get("checkpoint_required") is True
                and policy_decision.get("spawn_allowed") is False
            )
            if idle and not advanceable_slice and (
                policy_decision.get("decision") != "continue"
                or policy_decision.get("checkpoint_required") is not False
            ):
                document.update(
                    status="blocked",
                    blocker="Agent policy did not authorize resume: " + "; ".join(policy_decision["reasons"]),
                    recovery_status="blocked",
                    updated_at=_now(),
                )
                _atomic_write_yaml(destination, document)
            return {"ok": False, "resumed": False, "reason": "policy_blocked",
                    "policy_decision": policy_decision, "state": document}
        if not revision and (document["status"] == "blocked" or document["blocker"] is not None):
            return {"ok": False, "resumed": False, "reason": "blocked", "state": document}
        # Keep the original standalone crash transition for a newly pending write.
        standalone_crash = (
            policy_decision is None and not unresolved and document["pending_external_action"] is not None
            and document["recovery_status"] == "pending_external_action"
            and document["status"] == "running" and document["pending_action"] is None
        )
        if not standalone_crash and (not clean or document["pending_external_action"] is not None):
            return {"ok": False, "resumed": False, "reason": "reconcile_required", "state": document}
        if document.get("pending_external_action"):
            document.update(
                status="blocked",
                blocker=_external_hold(document["pending_external_action"]["action_hash"]),
                recovery_status="reconcile_required",
                updated_at=_now(),
            )
            _atomic_write_yaml(destination, document)
            return {"ok": False, "resumed": False, "reason": "reconcile_required", "state": document}
        pending = document.get("pending_action")
        if document.get("status") == "waiting_for_human" or (isinstance(pending, dict) and pending.get("gate")):
            if not isinstance(pending, dict) or not pending.get("gate"):
                return {
                    "ok": False,
                    "resumed": False,
                    "reason": "human_decision_required",
                    "state": document,
                }
            pending_hash = pending.get("action_hash")
            envelope_hash = _pending_envelope_hash(pending)
            matching_accept = None
            for dec in document.get("decisions", []):
                if dec.get("action_hash") != pending_hash:
                    continue
                if dec.get("outcome") in {"decline", "cancel", "revise"}:
                    matching_accept = None
                    continue
                if (
                    dec.get("outcome") == "accept"
                    and dec.get("gate") == pending.get("gate")
                    and dec.get("action_id") == pending.get("action_id")
                    and dec.get("scope") == list(pending.get("scope", []))
                    and dec.get("parameters_hash") == pending.get("parameters_hash")
                    and dec.get("resource_bounds") == pending.get("resource_bounds", {})
                    and dec.get("authorization_source") in {"policy_checkpoint", "local_tty"}
                    and dec.get("action_hash") == envelope_hash
                    and dec.get("preview_hash") == envelope_hash
                ):
                    matching_accept = dec
            if matching_accept is None:
                return {
                    "ok": False,
                    "resumed": False,
                    "reason": "human_decision_required",
                    "state": document,
                }
        if isinstance(pending, dict) and pending.get("retry_count", 0) >= pending.get("max_retries", 0):
            document.update(
                status="blocked",
                blocker="Retry bound exhausted for the pending action.",
                recovery_status="blocked",
                updated_at=_now(),
            )
            _atomic_write_yaml(destination, document)
            return {"ok": False, "resumed": False, "reason": "retry_exhausted", "state": document}
        document.update(status="running", blocker=None, recovery_status="clean", updated_at=_now())
        _require_valid(document, state_path=destination)
        _atomic_write_yaml(destination, document)
        return {"ok": True, "resumed": True, "policy_decision": policy_decision, "state": document}


def _verify_release_authorization_candidates(
    record: dict[str, Any], *, state_path: Path | None
) -> None:
    """Re-verify release_authorization input_hashes, parameters_hash, and candidate manifest on disk."""
    if "input_hashes" in record:
        in_hashes = record.get("input_hashes")
        if not isinstance(in_hashes, list) or not [
            h for h in in_hashes if isinstance(h, str) and h.strip()
        ]:
            raise WorkflowContractError(
                "release_authorization requires non-empty input_hashes"
            )
    params_hash = str(record.get("parameters_hash") or "").strip().lower()
    if not params_hash or params_hash == ("0" * 64):
        raise WorkflowContractError(
            "release_authorization requires a non-zero parameters_hash"
        )
    bounds = record.get("resource_bounds") or {}
    if not isinstance(bounds, dict):
        raise WorkflowContractError("release_authorization resource_bounds must be a mapping")
    raw_json = bounds.get("candidate_manifest_json")
    manifest_sha = bounds.get("candidate_manifest_sha256")
    if raw_json is None and manifest_sha is None:
        return
    if not isinstance(raw_json, str) or not raw_json.strip() or not isinstance(manifest_sha, str):
        raise WorkflowContractError(
            "release_authorization candidate manifest binding is incomplete or malformed"
        )
    try:
        manifest = json.loads(raw_json)
    except (ValueError, TypeError) as exc:
        raise WorkflowContractError(
            "release_authorization candidate manifest JSON is invalid"
        ) from exc
    if (
        not isinstance(manifest, dict)
        or not manifest
        or any(
            not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
            for k, v in manifest.items()
        )
    ):
        raise WorkflowContractError(
            "release_authorization candidate manifest must be a non-empty path->sha256 map"
        )
    sorted_manifest = dict(sorted(manifest.items()))
    if _canonical_hash(sorted_manifest) != str(manifest_sha).strip().lower():
        raise WorkflowContractError(
            "release_authorization candidate manifest digest mismatch"
        )
    if state_path is None:
        raise WorkflowContractError(
            "state_path is required to verify release_authorization candidate files on disk"
        )
    resolved_root, nested_project_dir, _ = _derive_workflow_roots(state_path)
    configured_wf_root = os.environ.get("RESEARCH_HUB_WORKFLOW_ROOT")
    if configured_wf_root and _raw_path_is_linked(configured_wf_root):
        raise WorkflowContractError(
            "RESEARCH_HUB_WORKFLOW_ROOT must not traverse a symlink or junction"
        )
    trusted_wf_root = (
        Path(configured_wf_root).expanduser().resolve()
        if configured_wf_root
        else None
    )
    research_root = (resolved_root / ".research").resolve()
    for rel_cand, expected_sha in sorted_manifest.items():
        cand_obj = Path(rel_cand)
        if (
            cand_obj.is_absolute()
            or cand_obj.anchor
            or ".." in cand_obj.parts
            or _rel_traverses_link(resolved_root, cand_obj)
        ):
            raise WorkflowContractError(
                f"release_authorization candidate_file {rel_cand!r} escapes workflow root or traverses a symlink"
            )
        try:
            cand = (resolved_root / cand_obj).resolve()
        except OSError as exc:
            raise WorkflowContractError(
                f"release_authorization candidate_file {rel_cand!r} cannot be resolved: {type(exc).__name__}"
            ) from exc
        if (
            not cand.is_relative_to(resolved_root)
            or (trusted_wf_root is not None and not cand.is_relative_to(trusted_wf_root))
            or cand != (resolved_root / cand_obj)
        ):
            raise WorkflowContractError(
                f"release_authorization candidate_file {rel_cand!r} escapes workflow root or traverses a symlink"
            )
        if nested_project_dir is not None and cand.is_relative_to(research_root):
            if not _strict_project_member(cand, nested_project_dir, resolved_root, cand_obj):
                raise WorkflowContractError(
                    f"release_authorization candidate_file {rel_cand!r} inside .research/ must belong to the selected project"
                )
        if not cand.is_file():
            raise WorkflowContractError(
                f"release_authorization candidate_file {rel_cand!r} is missing on disk"
            )
        observed_sha = hashlib.sha256(cand.read_bytes()).hexdigest().lower()
        if observed_sha != expected_sha.strip().lower():
            raise WorkflowContractError(
                f"release_authorization candidate_file {rel_cand!r} changed on disk since preparation"
            )


def complete_workflow(path: str | Path) -> dict[str, Any]:
    """Transition a release-stage workflow with accepted release_authorization to 'completed'."""

    if _state_path_is_linked(path):
        raise WorkflowContractError(
            "workflow state path or project directory must not be a symlink or escape its workspace"
        )
    destination = Path(path).expanduser().resolve()
    with file_lock(destination):
        document = load_state(destination)
        _require_valid(document, state_path=destination)
        if document.get("schema_version") != CURRENT_SCHEMA_VERSION:
            raise WorkflowContractError("migrate workflow state to 1.1 before completing")
        if document.get("current_stage") != "release":
            raise WorkflowContractError("cannot complete workflow unless current_stage == 'release'")
        if document.get("status") not in {"running", "completed"}:
            raise WorkflowContractError(
                f"cannot complete workflow from status {document.get('status')!r}"
            )
        if document.get("pending_external_action") is not None:
            raise WorkflowContractError(
                "cannot complete workflow while pending_external_action is unresolved"
            )
        if document.get("recovery_status") not in {"clean", "recovered"}:
            raise WorkflowContractError(
                f"cannot complete workflow with recovery_status {document.get('recovery_status')!r}"
            )

        decisions = document.get("decisions") or []
        active_release_accepts: dict[str, dict[str, Any]] = {}
        for dec in decisions:
            if not isinstance(dec, dict) or dec.get("gate") != "release_authorization":
                continue
            dec_hash = str(dec.get("action_hash") or "")
            outcome = dec.get("outcome")
            if outcome == "accept":
                active_release_accepts[dec_hash] = dec
            elif outcome in {"decline", "cancel", "revise"}:
                active_release_accepts.pop(dec_hash, None)

        pending = document.get("pending_action")
        if pending is not None:
            if not isinstance(pending, dict) or pending.get("gate") != "release_authorization":
                raise WorkflowContractError(
                    "cannot complete workflow while a non-release_authorization pending_action is present"
                )
            pending_hash = pending.get("action_hash")
            envelope_hash = _pending_envelope_hash(pending)
            if not pending_hash or pending_hash != envelope_hash:
                raise WorkflowContractError(
                    "pending release_authorization envelope hash mismatch; re-prepare before completing"
                )
            matching_accept = active_release_accepts.get(str(pending_hash))
            if (
                matching_accept is None
                or matching_accept.get("action_id") != pending.get("action_id")
                or matching_accept.get("scope") != list(pending.get("scope", []))
                or matching_accept.get("parameters_hash") != pending.get("parameters_hash")
                or matching_accept.get("resource_bounds") != pending.get("resource_bounds", {})
                or matching_accept.get("authorization_source")
                not in {"policy_checkpoint", "local_tty", "legacy_migration"}
                or (
                    matching_accept.get("authorization_source") != "legacy_migration"
                    and (
                        matching_accept.get("preview_hash") != envelope_hash
                        or str(matching_accept.get("parameters_hash") or "").lower() in {"", "0" * 64}
                    )
                )
            ):
                raise WorkflowContractError(
                    "pending release_authorization action lacks a matching accepted authorization decision"
                )
            if matching_accept.get("authorization_source") != "legacy_migration":
                _verify_release_authorization_candidates(pending, state_path=destination)

        valid_release_accepts = [
            dec
            for dec in active_release_accepts.values()
            if dec.get("authorization_source") in {"policy_checkpoint", "local_tty", "legacy_migration"}
            and (
                dec.get("authorization_source") == "legacy_migration"
                or (
                    isinstance(dec.get("parameters_hash"), str)
                    and dec["parameters_hash"].lower() != ("0" * 64)
                )
            )
        ]
        if not valid_release_accepts:
            raise WorkflowContractError(
                "completing workflow requires an accepted release_authorization decision with non-zero parameters_hash"
            )
        latest_accept = valid_release_accepts[-1]
        if latest_accept.get("authorization_source") != "legacy_migration":
            _verify_release_authorization_candidates(latest_accept, state_path=destination)

        document.update(
            status="completed",
            pending_action=None,
            pending_external_action=None,
            blocker=None,
            updated_at=_now(),
        )
        _require_valid(document, state_path=destination)
        _atomic_write_yaml(destination, document)
    return {
        "ok": True,
        "state_path": str(destination),
        "schema_version": document["schema_version"],
        "workflow_id": document["workflow_id"],
        "current_stage": "release",
        "status": "completed",
        "recovery_status": document["recovery_status"],
        "state": document,
    }


def migrate_document(
    document: dict[str, Any], *, state_path: str | Path | None = None
) -> tuple[dict[str, Any], list[str]]:
    version = str(document.get("schema_version", ""))
    if version == CURRENT_SCHEMA_VERSION:
        return deepcopy(document), []
    if version != "1.0":
        raise WorkflowContractError(f"unsupported workflow schema version: {version}")
    _require_valid(document, state_path=state_path)
    migrated = deepcopy(document)
    now = _now()
    migrated["schema_version"] = CURRENT_SCHEMA_VERSION
    migrated.setdefault("trace_id", uuid.uuid4().hex)
    migrated.setdefault("correlation_id", uuid.uuid4().hex)
    migrated.setdefault("policy_checkpoint_ref", None)
    migrated.setdefault("policy_hash", None)
    migrated.setdefault("evidence_packet_refs", [])
    migrated.setdefault("attempt_history", [])
    migrated.setdefault("pending_external_action", None)
    migrated.setdefault("external_write_ledger", [])
    migrated.setdefault("recovery_status", "clean")
    migrated.setdefault("migration_history", []).append(
        {"from_version": "1.0", "to_version": CURRENT_SCHEMA_VERSION, "migrated_at": now}
    )
    migrated.setdefault("blocker", None)
    _normalize_legacy_hash_fields(migrated)
    for action in migrated.get("actions", []):
        action.setdefault("action_hash", _action_hash(action))
    pending = migrated.get("pending_action")
    if isinstance(pending, dict):
        pending.setdefault("action_hash", _action_hash(pending))
        pending.setdefault("resource_bounds", {})
    for decision in migrated.get("decisions", []):
        decision.setdefault("action_hash", _canonical_hash(decision))
        decision.setdefault("rationale", decision.pop("summary", "Migrated v1.0 decision"))
        decision.setdefault("authorization_source", "legacy_migration")
    migrated["updated_at"] = now
    _require_valid(migrated, state_path=state_path)
    return migrated, ["schema_version: 1.0 -> 1.1", "added recovery, policy, trace, and migration fields"]


def migrate_workflow(path: str | Path, *, apply: bool = False) -> dict[str, Any]:
    if _state_path_is_linked(path):
        raise WorkflowContractError(
            "workflow state path or project directory must not be a symlink or escape its workspace"
        )
    destination = Path(path).expanduser().resolve()
    with file_lock(destination) if apply else nullcontext():
        original = load_state(destination)
        migrated, changes = migrate_document(original, state_path=destination)
        report: dict[str, Any] = {
            "ok": True,
            "applied": False,
            "dry_run": not apply,
            "state_path": str(destination),
            "from_version": original.get("schema_version"),
            "to_version": migrated.get("schema_version"),
            "changes": changes,
            "state": migrated,
        }
        if not apply or not changes:
            return report
        backup = destination.with_name(f"{destination.name}.v{original['schema_version']}.bak")
        if backup.exists():
            backup = destination.with_name(f"{destination.name}.{uuid.uuid4().hex[:8]}.bak")
        shutil.copy2(destination, backup)
        try:
            _atomic_write_yaml(destination, migrated)
        except Exception:
            # The atomic writer preserves the original destination.  Keep the backup
            # as explicit recovery evidence and propagate the failure.
            raise
        report.update(applied=True, dry_run=False, backup_path=str(backup))
        return report


def prepare_external_action(path: str | Path, action: dict[str, Any]) -> dict[str, Any]:
    """Persist an external action before execution and reject duplicate hashes."""

    if _state_path_is_linked(path):
        raise WorkflowContractError(
            "workflow state path or project directory must not be a symlink or escape its workspace"
        )
    destination = Path(path).expanduser().resolve()
    with file_lock(destination):
        document = load_state(destination)
        _require_valid(document, state_path=destination)
        if document["schema_version"] != CURRENT_SCHEMA_VERSION:
            raise WorkflowContractError("migrate workflow state before external action preparation")
        if document["status"] in TERMINAL_STATUSES:
            raise WorkflowContractError(
                f"cannot prepare an external action for terminal workflow: {document['status']}"
            )
        if document.get("pending_external_action") is not None:
            raise WorkflowContractError("an unresolved external action must be reconciled before preparing another")
        action_hash = action.get("action_hash") or _action_hash(action)
        if action.get("action_hash") and action["action_hash"] != _action_hash(action):
            raise WorkflowContractError("provided external action hash does not bind the complete action payload")
        if any(item["action_hash"] == action_hash for item in document["external_write_ledger"]):
            raise WorkflowContractError(f"external action already recorded: {action_hash}")
        pending = {**deepcopy(action), "action_hash": action_hash, "prepared_at": _now()}
        document.update(
            pending_external_action=pending,
            recovery_status="pending_external_action",
            updated_at=_now(),
        )
        _require_valid(document, state_path=destination)
        _atomic_write_yaml(destination, document)
    return {"ok": True, "action_hash": action_hash, "state": document}


def record_external_result(path: str | Path, *, action_hash: str, result_ref: str) -> dict[str, Any]:
    if _state_path_is_linked(path):
        raise WorkflowContractError(
            "workflow state path or project directory must not be a symlink or escape its workspace"
        )
    destination = Path(path).expanduser().resolve()
    with file_lock(destination):
        document = load_state(destination)
        # Reconcile/record already-executed external writes even if design_brief.md
        # was edited mid-flight; new work still checks disk readiness in prepare/resume.
        _require_valid(document)
        pending = document.get("pending_external_action")
        reconciling_stopped = False
        if isinstance(pending, dict) and pending.get("action_hash") == action_hash:
            pass
        else:
            already_logged = any(
                item.get("action_hash") == action_hash
                for item in document.get("external_write_ledger", [])
            )
            matching_blocked = [
                entry
                for entry in document.get("attempt_history", [])
                if entry.get("action_hash") == action_hash
                and entry.get("status") == "blocked"
                and any(
                    isinstance(ref, str) and ref.startswith("unresolved_external_action:")
                    for ref in (entry.get("evidence_refs") or [])
                )
            ]
            if (
                pending is None
                and document.get("status") in {"declined", "cancelled"}
                and document.get("recovery_status") == "reconcile_required"
                and matching_blocked
                and not already_logged
            ):
                reconciling_stopped = True
            else:
                raise WorkflowContractError("external result does not match the pending action")
        document["external_write_ledger"].append(
            {"action_hash": action_hash, "result_ref": result_ref, "completed_at": _now()}
        )
        if reconciling_stopped:
            next_attempt = max(
                (entry.get("attempt", 0) for entry in document.get("attempt_history", []) if entry.get("action_hash") == action_hash),
                default=0,
            ) + 1
            document.setdefault("attempt_history", []).append(
                {
                    "action_hash": action_hash,
                    "attempt": next_attempt,
                    "status": "success",
                    "recorded_at": _now(),
                    "evidence_refs": [result_ref],
                }
            )
            still_unresolved = any(
                entry.get("action_hash") != action_hash
                and entry.get("status") == "blocked"
                and any(
                    isinstance(ref, str) and ref.startswith("unresolved_external_action:")
                    for ref in (entry.get("evidence_refs") or [])
                )
                and not any(
                    ledger.get("action_hash") == entry.get("action_hash")
                    for ledger in document.get("external_write_ledger", [])
                )
                for entry in document.get("attempt_history", [])
            )
            document.update(
                pending_external_action=None,
                recovery_status="reconcile_required" if still_unresolved else "recovered",
                updated_at=_now(),
            )
        else:
            # Only this locked, matching result transaction can lift the
            # standalone hold. Resume never interprets a message as evidence.
            if (
                document["status"] == "blocked" and document["recovery_status"] == "reconcile_required"
                and document["blocker"] == _external_hold(action_hash)
                and pending is not None and pending["action_hash"] == action_hash
                and document["pending_action"] is None and not _unreconciled_history(document)
                and not document.get("policy_checkpoint_ref") and not document.get("policy_hash")
                and not os.environ.get(POLICY_ENV)
            ):
                document.update(status="running", blocker=None)
            document.update(
                pending_external_action=None,
                recovery_status="clean",
                updated_at=_now(),
            )
        _require_valid(document)
        _atomic_write_yaml(destination, document)
    return {"ok": True, "duplicate_prevented": True, "state": document}
