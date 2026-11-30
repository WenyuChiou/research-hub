"""Stage 4 confinement helpers & Stage 5 portable run-receipt ledger."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import posixpath
import py_compile
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from research_hub.design_brief import APPROVED_BRIEF_STATUSES, check_design_brief_readiness
from research_hub.locks import file_lock


DEFAULT_PROTECTED_PATHS: tuple[str, ...] = (".research", ".paper", ".git")
_SCHEMA_PATH = Path(__file__).with_name("schemas") / "research-run-receipt-1.0.json"
_PROJECT_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,62}\Z")
_RUN_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "abandoned", "cancelled"})
_SNAPSHOT_ROOT_VCS_KEY = "/__root_vcs__"
_SNAPSHOT_NESTED_VCS_PREFIX = "/__nested_vcs__/"
_SNAPSHOT_ENCLOSING_VCS_KEY = "/__enclosing_vcs__"
_SNAPSHOT_GIT_CTRL_PREFIX = "/__git_ctrl__/"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_receipt_validator() -> Draft202012Validator:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _normalize_rel(path: str) -> str:
    cleaned = path.replace("\\", "/").strip().strip("/")
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned)
    return "" if norm == "." else norm


def _split_scope_parts(path: str, *, allow_win_sep: bool | None = None) -> tuple[str, ...]:
    """Split a path into clean components without mutating literal POSIX backslashes or filename whitespace."""
    use_win = (os.sep == "\\") if allow_win_sep is None else allow_win_sep
    s = path.replace("\\", "/") if use_win else path
    s = s.strip("/")
    if not s or s == ".":
        return ()
    norm = posixpath.normpath(s)
    if not norm or norm == ".":
        return ()
    return tuple(part for part in norm.split("/") if part)


def _matches_prefix(rel_path: str, prefix: str, *, case_insensitive: bool = False) -> bool:
    path_parts = _split_scope_parts(rel_path)
    pref_parts = _split_scope_parts(prefix)
    if not path_parts or not pref_parts or len(path_parts) < len(pref_parts):
        return False
    if case_insensitive:
        return tuple(p.lower() for p in path_parts[: len(pref_parts)]) == tuple(p.lower() for p in pref_parts)
    return path_parts[: len(pref_parts)] == pref_parts


def _is_protected_rel(rel_path: str, normalized_protected: list[str]) -> bool:
    native_parts_lower = [part.lower() for part in _split_scope_parts(rel_path)]
    win_parts_lower = [part.lower() for part in _split_scope_parts(rel_path.strip(), allow_win_sep=True)]
    if not native_parts_lower and not win_parts_lower:
        return False
    for prot in normalized_protected:
        if _matches_prefix(rel_path, prot, case_insensitive=True):
            return True
        prot_win = _split_scope_parts(prot.strip(), allow_win_sep=True)
        if prot_win and len(win_parts_lower) >= len(prot_win) and win_parts_lower[: len(prot_win)] == [p.lower() for p in prot_win]:
            return True
        if "/" not in prot and (prot.lower() in native_parts_lower or prot.lower() in win_parts_lower):
            return True
    return False


def _validate_project_id(project_id: str | None) -> str | None:
    if project_id is None:
        return None
    if not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id):
        raise ValueError(f"Invalid project_id: {project_id!r}")
    return project_id


def _safe_plan_version(rec: dict[str, Any]) -> int:
    rev = rec.get("design_revision")
    if not isinstance(rev, dict):
        return 1
    raw = rev.get("plan_version", 1)
    try:
        return int(raw) if raw is not None else 1
    except (TypeError, ValueError):
        return 1


def _canonical_sort_val(val: Any) -> tuple[int, str]:
    if val is None:
        return (0, "")
    return (1, json.dumps(val, sort_keys=True, ensure_ascii=False, default=str))


def _validate_rel_member_path(
    raw: Any,
    label: str,
    root: Path,
    *,
    project_id: str | None = None,
) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label} must be a non-empty relative path string")
    if raw != raw.strip() or any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"{label} must not contain leading/trailing whitespace or newlines: {raw!r}")
    if raw.endswith(("/", "\\")):
        raise ValueError(f"{label} must name a file, not a directory path ending with a slash: {raw!r}")
    if raw.startswith(("/", "\\")) or Path(raw).is_absolute() or Path(raw).anchor:
        raise ValueError(f"{label} must be relative to project_root: {raw!r}")
    if _raw_rel_has_linked_component(raw, root):
        raise ValueError(f"{label} must not traverse a symlink or junction: {raw!r}")
    rel = _normalize_rel(raw)
    if not rel or rel == ".":
        raise ValueError(f"{label} must be a non-empty relative path string")
    parts = Path(rel).parts
    if project_id is not None and parts and parts[0].lower() == ".research":
        if not (
            len(parts) >= 3
            and parts[1].lower() == "projects"
            and parts[2] == project_id
        ):
            raise ValueError(f"{label} escapes project .research/projects/{project_id}/ scope: {raw!r}")
    cur = root
    for part in parts:
        cur = cur / part
        if _is_linked_node(cur):
            raise ValueError(f"{label} must not traverse a symlink or junction: {raw!r}")
    candidate = (root / rel).resolve()
    if not candidate.is_relative_to(root) or candidate != (root / rel):
        raise ValueError(f"{label} escapes project_root: {raw!r}")
    return rel


def _check_no_linked_ancestor_or_raise_oserror(path: str | Path) -> None:
    raw_p = Path(path).expanduser()
    msg = "project_root must not be or traverse a symlink or junction"
    if raw_p.drive and not raw_p.is_absolute():
        raise ValueError(msg)
    skip_posix_system = {Path("/var"), Path("/tmp"), Path("/etc")} if sys.platform == "darwin" else set()
    if raw_p.is_absolute():
        cur = Path(raw_p.anchor) if raw_p.anchor else Path("/")
        parts_to_check = raw_p.parts[1:] if raw_p.anchor else raw_p.parts
    else:
        cwd = Path.cwd()
        for anc in reversed([cwd, *cwd.parents]):
            if anc not in skip_posix_system:
                _reject_linked_or_raise_oserror(anc, msg)
        cur = cwd
        parts_to_check = raw_p.parts
    if cur not in skip_posix_system:
        _reject_linked_or_raise_oserror(cur, msg)
    for part in parts_to_check:
        if part in ("", "."):
            continue
        if part == "..":
            cur = cur.parent
            continue
        cur = cur / part
        if cur not in skip_posix_system:
            _reject_linked_or_raise_oserror(cur, msg)


def _has_any_linked_ancestor(path: str | Path) -> bool:
    raw_p = Path(path).expanduser()
    if raw_p.drive and not raw_p.is_absolute():
        return True
    skip_posix_system = {Path("/var"), Path("/tmp"), Path("/etc")} if sys.platform == "darwin" else set()
    if raw_p.is_absolute():
        cur = Path(raw_p.anchor) if raw_p.anchor else Path("/")
        parts_to_check = raw_p.parts[1:] if raw_p.anchor else raw_p.parts
    else:
        cwd = Path.cwd()
        for anc in reversed([cwd, *cwd.parents]):
            if anc not in skip_posix_system and _is_linked_node(anc):
                return True
        cur = cwd
        parts_to_check = raw_p.parts
    if cur not in skip_posix_system and _is_linked_node(cur):
        return True
    for part in parts_to_check:
        if part in ("", "."):
            continue
        if part == "..":
            cur = cur.parent
            continue
        cur = cur / part
        if cur not in skip_posix_system and _is_linked_node(cur):
            return True
    return False


def _raw_rel_has_linked_component(raw: Any, root: Path) -> bool:
    if not isinstance(raw, str):
        return True
    cleaned = raw.replace("\\", "/").strip()
    if not cleaned or cleaned.startswith("/") or Path(cleaned).is_absolute() or Path(cleaned).anchor:
        return True
    cur = root
    if _is_linked_node(cur):
        return True
    for part in Path(cleaned).parts:
        if part in ("", "."):
            continue
        if part == "..":
            if cur == root:
                return True
            cur = cur.parent
            continue
        cur = cur / part
        if _is_linked_node(cur):
            return True
    return False


def _git_status_entries(project_root: Path) -> tuple[bool, list[tuple[str, str]], str | None]:
    """Return (ok, [(status_code, project_relative_path)], error_msg)."""
    root = project_root.resolve()
    top = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if top.returncode != 0:
        return False, [], "git rev-parse --show-toplevel failed (provide before_snapshot for non-Git trees)"
    toplevel = Path(top.stdout.strip()).resolve()
    if root != toplevel:
        ignored = subprocess.run(
            ["git", "-C", str(toplevel), "check-ignore", "-q", "--", str(root)],
            capture_output=True,
            check=False,
        )
        if ignored.returncode == 0:
            return False, [], "project_root is ignored by enclosing Git repository (provide before_snapshot)"
    raw = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
            "--ignored=matching",
        ],
        capture_output=True,
        check=False,
    )
    if raw.returncode != 0:
        return False, [], "git status --porcelain=v1 failed"
    items = raw.stdout.split(b"\x00")
    changed: list[tuple[str, str]] = []
    seen_entries: set[tuple[str, str]] = set()
    idx = 0
    while idx < len(items):
        entry = items[idx]
        idx += 1
        if len(entry) < 4:
            continue
        status_code = entry[:2].decode("utf-8", errors="replace")
        rel_from_top = entry[3:].decode("utf-8", errors="replace")
        candidates = [rel_from_top]
        if ("R" in status_code or "C" in status_code) and idx < len(items):
            candidates.append(items[idx].decode("utf-8", errors="replace"))
            idx += 1
        for candidate in candidates:
            full_lex = Path(os.path.normpath(os.path.join(str(toplevel), *Path(candidate).parts)))
            try:
                rel = full_lex.relative_to(root).as_posix()
            except ValueError:
                rel = "__outside_project__/" + candidate.replace("\\", "/")
            key = (status_code, rel)
            if key not in seen_entries:
                seen_entries.add(key)
                changed.append(key)
    return True, changed, None


def _git_committed_diff_entries(project_root: Path, baseline_commit: str) -> tuple[bool, list[str], str | None]:
    """Return (ok, [project_relative_path], error_msg) for committed edits between baseline_commit and HEAD."""
    commit_ref = str(baseline_commit or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", commit_ref):
        return (
            False,
            [],
            f"baseline_commit must be a full commit SHA OID (not a symbolic or moving ref): {baseline_commit!r}",
        )
    root = project_root.resolve()
    top = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if top.returncode != 0:
        return False, [], "git rev-parse --show-toplevel failed for baseline_commit"
    toplevel = Path(top.stdout.strip()).resolve()
    verified = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"{commit_ref}^{{commit}}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if verified.returncode != 0:
        return False, [], f"Unresolvable baseline_commit reference: {commit_ref!r}"
    obj_type = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-t", commit_ref],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if obj_type.returncode != 0 or obj_type.stdout.strip() != "commit":
        actual_type = obj_type.stdout.strip() or "unknown"
        return (
            False,
            [],
            f"baseline_commit must reference a commit object OID, not {actual_type!r}: {commit_ref!r}",
        )
    anc = subprocess.run(
        ["git", "-C", str(root), "merge-base", "--is-ancestor", commit_ref, "HEAD"],
        capture_output=True,
        check=False,
    )
    if anc.returncode != 0:
        return False, [], f"HEAD does not descend from baseline_commit {commit_ref!r} (history rewritten)"
    diff_res = subprocess.run(
        ["git", "-C", str(root), "diff", "--no-renames", "--name-only", "-z", commit_ref, "HEAD", "--"],
        capture_output=True,
        check=False,
    )
    if diff_res.returncode != 0:
        return False, [], "git diff against baseline_commit failed"
    log_res = subprocess.run(
        ["git", "-C", str(root), "log", "--no-renames", "--format=", "--name-only", "-z", f"{commit_ref}..HEAD", "--"],
        capture_output=True,
        check=False,
    )
    if log_res.returncode != 0:
        return False, [], "git log against baseline_commit failed"
    rels: list[str] = []
    seen: set[str] = set()
    for raw_item in diff_res.stdout.split(b"\x00") + log_res.stdout.split(b"\x00"):
        if not raw_item:
            continue
        cand = raw_item.decode("utf-8", errors="replace")
        full_lex = Path(os.path.normpath(os.path.join(str(toplevel), *Path(cand).parts)))
        try:
            rel = full_lex.relative_to(root).as_posix()
        except ValueError:
            rel = "__outside_project__/" + cand.replace("\\", "/")
        if rel not in seen:
            seen.add(rel)
            rels.append(rel)
    return True, rels, None


def _git_status_paths(project_root: Path) -> list[str]:
    ok, entries, _err = _git_status_entries(project_root)
    return [rel for code, rel in entries if code != "!!"] if ok else []


def _capture_git_control_metadata(git_dir: Path, snapshot_prefix: str, snapshot: dict[str, str]) -> None:
    """Capture tamper-sensitive Git control files (.git/config, description, hooks/*, info/*) without mutable commit state."""
    for entry_name in ("config", "description", "hooks", "info"):
        target = git_dir / entry_name
        rel_key = f"{snapshot_prefix}/{entry_name}"
        if _is_linked_node(target):
            try:
                snapshot[rel_key] = f"__symlink__:{os.readlink(target)}"
            except OSError as exc:
                snapshot[rel_key] = f"__symlink_error__:{type(exc).__name__}"
            continue
        if target.is_file():
            try:
                snapshot[rel_key] = _file_sha256(target)
            except OSError as exc:
                snapshot[rel_key] = f"__unreadable__:{type(exc).__name__}"
        elif target.is_dir():
            for dp, dns, fns in os.walk(target):
                kept_dns: list[str] = []
                for sd in sorted(dns):
                    sd_path = Path(dp) / sd
                    sd_rel = f"{snapshot_prefix}/{sd_path.relative_to(git_dir).as_posix()}"
                    if _is_linked_node(sd_path):
                        try:
                            snapshot[sd_rel] = f"__symlink__:{os.readlink(sd_path)}"
                        except OSError as exc:
                            snapshot[sd_rel] = f"__symlink_error__:{type(exc).__name__}"
                        continue
                    kept_dns.append(sd)
                dns[:] = kept_dns
                for sfn in sorted(fns):
                    sf_path = Path(dp) / sfn
                    sf_rel = f"{snapshot_prefix}/{sf_path.relative_to(git_dir).as_posix()}"
                    if _is_linked_node(sf_path):
                        try:
                            snapshot[sf_rel] = f"__symlink__:{os.readlink(sf_path)}"
                        except OSError as exc:
                            snapshot[sf_rel] = f"__symlink_error__:{type(exc).__name__}"
                        continue
                    try:
                        snapshot[sf_rel] = _file_sha256(sf_path)
                    except OSError as exc:
                        snapshot[sf_rel] = f"__unreadable__:{type(exc).__name__}"


def capture_tree_snapshot(root: str | Path) -> dict[str, str]:
    """Capture SHA-256 digests of files under ``root`` (excluding `.git/`)."""
    raw_root = Path(root)
    if _has_any_linked_ancestor(raw_root):
        return {".": "__symlink_error__:SymlinkRoot"}
    base = raw_root.resolve()
    snapshot: dict[str, str] = {}
    if not base.exists():
        return {".": "__unreadable__:FileNotFoundError"}
    if not base.is_dir():
        return {".": "__unreadable__:NotADirectoryError"}

    def _on_walk_error(exc: OSError) -> None:
        bad_path = getattr(exc, "filename", None)
        if bad_path:
            try:
                rel = Path(bad_path).resolve().relative_to(base).as_posix()
            except Exception:
                rel = "__walk_error__"
        else:
            rel = "__walk_error__"
        snapshot[rel] = f"__unreadable__:{type(exc).__name__}"

    anc_markers: list[str] = []
    for depth, anc in enumerate(base.parents, start=1):
        git_node = anc / ".git"
        if _is_linked_node(git_node):
            anc_markers.append(f"{depth}:link")
        elif git_node.is_dir():
            anc_markers.append(f"{depth}:dir")
        elif git_node.is_file():
            try:
                ptr_sha = _file_sha256(git_node)[:16]
            except OSError:
                ptr_sha = "unreadable"
            anc_markers.append(f"{depth}:file:{ptr_sha}")
        elif git_node.exists():
            anc_markers.append(f"{depth}:other")
    if anc_markers or os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        top = subprocess.run(
            ["git", "-C", str(base), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        dirs_sig = ""
        if top.returncode == 0:
            top_res = Path(top.stdout.strip()).resolve()
            if top_res == base:
                vcs_mode = "self"
            else:
                ignored = subprocess.run(
                    ["git", "-C", str(top_res), "check-ignore", "-q", "--", str(base)],
                    capture_output=True,
                    check=False,
                )
                if ignored.returncode == 0:
                    vcs_mode = "ignored"
                elif ignored.returncode == 1:
                    vcs_mode = "active"
                else:
                    vcs_mode = "error"
            gdirs = subprocess.run(
                ["git", "-C", str(base), "rev-parse", "--git-dir", "--git-common-dir"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if gdirs.returncode == 0:
                norm_gdirs: list[str] = []
                for raw_gd in gdirs.stdout.splitlines():
                    cand_gd = raw_gd.strip()
                    if not cand_gd:
                        continue
                    p_gd = Path(cand_gd)
                    resolved_gd = str((p_gd if p_gd.is_absolute() else (base / p_gd)).resolve())
                    norm_gdirs.append(resolved_gd)
                dirs_sig = hashlib.sha256("\n".join(norm_gdirs).encode("utf-8")).hexdigest()[:16]
            else:
                dirs_sig = f"err:{gdirs.returncode}"
        else:
            vcs_mode = "broken"
        snapshot[_SNAPSHOT_ENCLOSING_VCS_KEY] = (
            f"ancestors={','.join(anc_markers)};mode={vcs_mode};dirs={dirs_sig}"
        )

    for dirpath, dirnames, filenames in os.walk(base, onerror=_on_walk_error):
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            d_path = Path(dirpath) / d
            if _is_linked_node(d_path):
                rel_d = d_path.relative_to(base).as_posix()
                try:
                    snapshot[rel_d] = f"__symlink__:{os.readlink(d_path)}"
                except OSError as exc:
                    snapshot[rel_d] = f"__symlink_error__:{type(exc).__name__}"
                continue
            if d.lower() in {".git", "__pycache__"}:
                if d.lower() == ".git":
                    if Path(dirpath) == base:
                        snapshot[_SNAPSHOT_ROOT_VCS_KEY] = "__vcs_dir__"
                        _capture_git_control_metadata(d_path, f"{_SNAPSHOT_GIT_CTRL_PREFIX}.git", snapshot)
                    else:
                        rel_parent = Path(dirpath).relative_to(base).as_posix()
                        snapshot[f"{_SNAPSHOT_NESTED_VCS_PREFIX}{rel_parent}"] = "__vcs_dir__"
                        _capture_git_control_metadata(
                            d_path, f"{_SNAPSHOT_GIT_CTRL_PREFIX}{rel_parent}/.git", snapshot
                        )
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            file_path = Path(dirpath) / name
            rel = file_path.relative_to(base).as_posix()
            if _is_linked_node(file_path):
                try:
                    snapshot[rel] = f"__symlink__:{os.readlink(file_path)}"
                except OSError as exc:
                    snapshot[rel] = f"__symlink_error__:{type(exc).__name__}"
                continue
            try:
                snapshot[rel] = _file_sha256(file_path)
            except OSError as exc:
                snapshot[rel] = f"__unreadable__:{type(exc).__name__}"
    return snapshot


def diff_snapshots(before: dict[str, str], after: dict[str, str]) -> list[str]:
    changed: list[str] = []
    for path in sorted(set(before) | set(after)):
        if before.get(path) != after.get(path):
            changed.append(path)
    return changed


def _append_checked_git_paths(
    root: Path,
    changed: list[str],
    extra_rels: list[str],
    inventory_error: str | None,
) -> str | None:
    """Append unseen Git paths to changed while checking path components for links."""
    seen_c = set(changed)
    for crel in extra_rels:
        if crel not in seen_c:
            seen_c.add(crel)
            changed.append(crel)
        if crel.startswith("__outside_project__/"):
            continue
        cur = root
        for part in Path(crel).parts:
            cur = cur / part
            if _is_linked_node(cur):
                return inventory_error or f"Unsafe symlink or junction in Git path: {crel}"
    return inventory_error


def _merge_git_staged_index_if_repo(
    root: Path,
    changed: list[str],
    inventory_error: str | None,
    git_entries_out: list[tuple[str, str]] | None = None,
) -> tuple[bool, str | None]:
    """When root is an active Git checkout (not an ignored subdir), merge non-ignored Git status paths."""
    top = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    has_git_ancestor = any(
        (anc / ".git").exists() or (anc / ".git").is_symlink()
        for anc in (root, *root.parents)
    )
    if top.returncode != 0:
        stderr_l = (top.stderr or "").lower()
        if has_git_ancestor or "or any of the parent directories" not in stderr_l:
            return True, (
                inventory_error
                or f"git index inspection failed: {(top.stderr or '').strip() or 'git rev-parse failed'}"
            )
        return False, inventory_error
    toplevel = Path(top.stdout.strip()).resolve()
    if root != toplevel:
        ignored = subprocess.run(
            ["git", "-C", str(toplevel), "check-ignore", "-q", "--", str(root)],
            capture_output=True,
            check=False,
        )
        if ignored.returncode == 0:
            return False, inventory_error
    git_ok, entries, git_err = _git_status_entries(root)
    if not git_ok:
        return True, (inventory_error or git_err or "git index inspection failed")
    if git_entries_out is not None:
        git_entries_out.extend(entries)
    status_paths = [rel for code, rel in entries if code != "!!"]
    return True, _append_checked_git_paths(root, changed, status_paths, inventory_error)


def _merge_baseline_commit_changes(
    root: Path,
    changed: list[str],
    baseline_commit: str | None,
    inventory_error: str | None,
    *,
    check_git_index: bool = False,
    git_entries_out: list[tuple[str, str]] | None = None,
) -> str | None:
    """Merge committed edits (and optionally staged/working Git status) into changed and validate linked paths."""
    if baseline_commit is None:
        return inventory_error
    extra_rels: list[str] = []
    if check_git_index:
        git_ok, entries, git_err = _git_status_entries(root)
        if not git_ok:
            return inventory_error or git_err or "git index inspection failed"
        if git_entries_out is not None:
            git_entries_out.extend(entries)
        for status_code, rel in entries:
            if status_code == "!!":
                continue
            if len(status_code) >= 2 and status_code[0] not in (" ", "?", "!"):
                extra_rels.append(rel)
            elif not rel.startswith("__outside_project__/"):
                cur_s = root
                for part in Path(rel).parts:
                    cur_s = cur_s / part
                    if _is_linked_node(cur_s) and not inventory_error:
                        inventory_error = f"Unsafe symlink or junction in Git path: {rel}"
                        break
    c_ok, c_rels, c_err = _git_committed_diff_entries(root, baseline_commit)
    if not c_ok:
        return inventory_error or c_err or "git diff against baseline_commit failed"
    extra_rels.extend(c_rels)
    return _append_checked_git_paths(root, changed, extra_rels, inventory_error)


def _ignore_file_has_rules(path: Path) -> bool:
    """Return True when a Git ignore file has linked ancestors/leaf, is unreadable, or defines non-comment rules."""
    if _has_any_linked_ancestor(path):
        return True
    if sys.platform == "win32":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        invalid_handle = wintypes.HANDLE(-1).value
        handle = kernel32.CreateFileW(
            str(path),
            0x80000000,  # GENERIC_READ
            7,           # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
            None,
            3,           # OPEN_EXISTING
            0x00200000,  # FILE_FLAG_OPEN_REPARSE_POINT
            None,
        )
        if handle == invalid_handle:
            err = ctypes.get_last_error()
            if err in (2, 3):  # ERROR_FILE_NOT_FOUND / ERROR_PATH_NOT_FOUND
                return False
            return True
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        except OSError:
            kernel32.CloseHandle(handle)
            return True
    else:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(path, flags)
        except (FileNotFoundError, NotADirectoryError):
            return False
        except OSError:
            return True

    try:
        st = os.fstat(fd)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        is_reparse = bool(getattr(st, "st_file_attributes", 0) & reparse_flag)
        if not stat.S_ISREG(st.st_mode) or is_reparse:
            os.close(fd)
            return True
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as handle_f:
            content = handle_f.read()
    except OSError:
        return True
    return any(line.strip() and not line.lstrip().startswith("#") for line in content.splitlines())


def _repo_has_active_ignore_rules(root: Path, entries: list[tuple[str, str]]) -> bool:
    """Return True when Git ignore rules or ignored entries exist across repo, ancestor, global, or system configs."""
    if any(code == "!!" for code, _rel in entries):
        return True
    for _dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d.lower() != ".git" and not _is_linked_node(Path(_dp) / d)]
        for fn in fns:
            if fn.lower() == ".gitignore" and _ignore_file_has_rules(Path(_dp) / fn):
                return True
    top = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if top.returncode != 0:
        return True
    toplevel = Path(top.stdout.strip()).resolve()
    cur = root.parent
    while cur.is_relative_to(toplevel):
        if _ignore_file_has_rules(cur / ".gitignore"):
            return True
        if cur == toplevel:
            break
        cur = cur.parent
    excl = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--git-path", "info/exclude"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if excl.returncode != 0:
        return True
    if excl.stdout.strip():
        excl_raw = Path(excl.stdout.strip())
        excl_path = excl_raw if excl_raw.is_absolute() else (root / excl_raw)
        if _ignore_file_has_rules(excl_path):
            return True
    cfg = subprocess.run(
        ["git", "-C", str(root), "config", "--type=path", "--get", "core.excludesFile"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if cfg.returncode not in (0, 1):
        return True
    if cfg.returncode == 0:
        raw_cfg = cfg.stdout.strip()
        if raw_cfg:
            cfg_path = Path(raw_cfg).expanduser()
            if not cfg_path.is_absolute():
                cfg_path = root / cfg_path
            if _ignore_file_has_rules(cfg_path):
                return True
    else:
        xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg_cfg:
            if _ignore_file_has_rules(Path(xdg_cfg).expanduser() / "git" / "ignore"):
                return True
        else:
            candidates: list[str] = []
            for key in ("HOME", "USERPROFILE"):
                val = os.environ.get(key, "").strip()
                if val and val not in candidates:
                    candidates.append(val)
            home_str = str(Path.home())
            if home_str and home_str not in candidates:
                candidates.append(home_str)
            hd = os.environ.get("HOMEDRIVE", "").strip()
            hp = os.environ.get("HOMEPATH", "").strip()
            if hd and hp:
                combined = hd + hp
                if combined not in candidates:
                    candidates.append(combined)
            for home_cand in candidates:
                if _ignore_file_has_rules(Path(home_cand) / ".config" / "git" / "ignore"):
                    return True
    return False


def _inspect_git_ignored_entries(
    root: Path,
    entries: list[tuple[str, str]],
    normalized_protected: list[str],
    normalized_allowed: list[str],
    inventory_error: str | None,
    ignored_protected: list[str],
    in_scope_ignored_py: list[str],
    *,
    collect_ignored_protected: bool = True,
) -> str | None:
    """Walk Git-ignored (!!) entries to enforce link safety, protected-path guards, and Python compilation."""
    for status_code, ign_rel in entries:
        if status_code != "!!":
            continue
        if ign_rel.startswith("__outside_project__/"):
            continue
        norm_ign = _normalize_rel(ign_rel) or ign_rel
        cur_ign = root
        ign_linked = False
        for part in Path(norm_ign).parts:
            cur_ign = cur_ign / part
            if _is_linked_node(cur_ign):
                ign_linked = True
                if not inventory_error:
                    inventory_error = f"Unsafe symlink or junction in ignored Git path: {norm_ign}"
                break
        if ign_linked:
            continue
        if _is_protected_rel(norm_ign, normalized_protected):
            if collect_ignored_protected and norm_ign not in ignored_protected:
                ignored_protected.append(norm_ign)
            continue
        ign_dir = root / norm_ign
        if ign_dir.is_dir():
            ign_walk_errors: list[str] = []

            def _on_ign_walk_error(exc: OSError) -> None:
                bad = getattr(exc, "filename", None)
                ign_walk_errors.append(f"{bad or norm_ign}: {type(exc).__name__}")

            for dp, dns, fns in os.walk(ign_dir, onerror=_on_ign_walk_error):
                kept_dns: list[str] = []
                for d in sorted(dns):
                    d_full = Path(dp) / d
                    sub_rel = d_full.relative_to(root).as_posix()
                    if collect_ignored_protected and _is_protected_rel(sub_rel, normalized_protected) and sub_rel not in ignored_protected:
                        ignored_protected.append(sub_rel)
                    if _is_linked_node(d_full):
                        if not inventory_error:
                            inventory_error = f"Unsafe symlink or junction in ignored Git path: {sub_rel}"
                        continue
                    if d.lower() != ".git":
                        kept_dns.append(d)
                dns[:] = kept_dns
                for fn in sorted(fns):
                    f_full = Path(dp) / fn
                    f_rel = f_full.relative_to(root).as_posix()
                    if _is_linked_node(f_full) and not inventory_error:
                        inventory_error = f"Unsafe symlink or junction in ignored Git path: {f_rel}"
                    if _is_protected_rel(f_rel, normalized_protected):
                        if collect_ignored_protected and f_rel not in ignored_protected:
                            ignored_protected.append(f_rel)
                    elif f_rel.endswith(".py") and any(_matches_prefix(f_rel, allow) for allow in normalized_allowed):
                        if f_rel not in in_scope_ignored_py:
                            in_scope_ignored_py.append(f_rel)
            if ign_walk_errors and not inventory_error:
                inventory_error = f"Unable to inspect ignored directory tree: {ign_walk_errors[:3]}"
        elif norm_ign.endswith(".py") and any(_matches_prefix(norm_ign, allow) for allow in normalized_allowed):
            if norm_ign not in in_scope_ignored_py:
                in_scope_ignored_py.append(norm_ign)
    return inventory_error


def verify_delegate_scope(
    project_root: str | Path,
    *,
    allowed_paths: list[str] | tuple[str, ...],
    protected_paths: list[str] | tuple[str, ...] = DEFAULT_PROTECTED_PATHS,
    expected_files: list[str] | tuple[str, ...] = (),
    before_snapshot: dict[str, str] | None = None,
    baseline_commit: str | None = None,
    compile_python: bool = True,
) -> dict[str, Any]:
    """Fail-closed check ensuring delegated code edits stay inside allowed scope and compile."""
    root = Path(project_root).resolve()
    normalized_allowed = [_normalize_rel(p) for p in allowed_paths if _normalize_rel(p)]
    normalized_protected = [_normalize_rel(p) for p in protected_paths if _normalize_rel(p)]

    inventory_error: str | None = None
    ignored_protected: list[str] = []
    in_scope_ignored_py: list[str] = []
    has_active_ignore_rules = False
    active_git_without_commit_baseline = False
    if _has_any_linked_ancestor(project_root) or not root.exists() or not root.is_dir():
        changed: list[str] = []
        inventory_error = f"Workspace root does not exist, is linked, or is not a directory: {root}"
    elif before_snapshot is not None:
        after_snapshot = capture_tree_snapshot(root)
        bad_entries = [
            f"{k} ({v.split(':', 1)[0]})"
            for k, v in list(before_snapshot.items()) + list(after_snapshot.items())
            if isinstance(v, str) and v.startswith(("__symlink__", "__symlink_error__", "__unreadable__"))
        ]
        if bad_entries:
            inventory_error = f"Unsafe or unreadable files detected during snapshot: {bad_entries[:5]}"
        changed = []
        seen_changed: set[str] = set()
        enclosing_vcs_changed = False
        for p in diff_snapshots(before_snapshot, after_snapshot):
            if p == _SNAPSHOT_ROOT_VCS_KEY:
                mapped = ".git"
            elif p.startswith(_SNAPSHOT_NESTED_VCS_PREFIX):
                mapped = f"{p[len(_SNAPSHOT_NESTED_VCS_PREFIX):]}/.git"
            elif p == _SNAPSHOT_ENCLOSING_VCS_KEY:
                enclosing_vcs_changed = True
                mapped = ".git"
            elif p.startswith(_SNAPSHOT_GIT_CTRL_PREFIX):
                mapped = p[len(_SNAPSHOT_GIT_CTRL_PREFIX):]
            else:
                mapped = p
            if mapped not in seen_changed:
                seen_changed.add(mapped)
                changed.append(mapped)
        snap_git_entries: list[tuple[str, str]] = []
        if baseline_commit is not None:
            inventory_error = _merge_baseline_commit_changes(
                root,
                changed,
                baseline_commit,
                inventory_error,
                check_git_index=True,
                git_entries_out=snap_git_entries,
            )
        else:
            active_git_without_commit_baseline, inventory_error = _merge_git_staged_index_if_repo(
                root,
                changed,
                inventory_error,
                git_entries_out=snap_git_entries,
            )
        if snap_git_entries:
            inventory_error = _inspect_git_ignored_entries(
                root,
                snap_git_entries,
                normalized_protected,
                normalized_allowed,
                inventory_error,
                ignored_protected,
                in_scope_ignored_py,
                collect_ignored_protected=False,
            )
        if enclosing_vcs_changed and not inventory_error:
            inventory_error = "Enclosing Git repository state changed during snapshot verification"
    else:
        git_ok, entries, git_err = _git_status_entries(root)
        if not git_ok:
            changed = []
            inventory_error = git_err or "git inventory unavailable"
        else:
            changed = [rel for status_code, rel in entries if status_code != "!!"]
            inventory_error = _merge_baseline_commit_changes(
                root, changed, baseline_commit, inventory_error
            )
            for rel in changed:
                if rel.startswith("__outside_project__/"):
                    continue
                cur = root
                for part in Path(rel).parts:
                    cur = cur / part
                    if _is_linked_node(cur):
                        inventory_error = f"Unsafe symlink or junction in changed Git path: {rel}"
                        break
                if inventory_error:
                    break
            has_active_ignore_rules = _repo_has_active_ignore_rules(root, entries)
            inventory_error = _inspect_git_ignored_entries(
                root,
                entries,
                normalized_protected,
                normalized_allowed,
                inventory_error,
                ignored_protected,
                in_scope_ignored_py,
                collect_ignored_protected=True,
            )

    protected_violations: list[str] = list(ignored_protected)
    out_of_scope: list[str] = []
    for rel in changed:
        if _is_protected_rel(rel, normalized_protected):
            if rel not in protected_violations:
                protected_violations.append(rel)
        elif not any(_matches_prefix(rel, allow) for allow in normalized_allowed):
            if rel not in out_of_scope:
                out_of_scope.append(rel)

    missing_expected: list[str] = []
    empty_expected: list[str] = []
    in_scope_expected_py: list[str] = []
    for raw_expected in expected_files:
        rel_exp = _normalize_rel(raw_expected)
        if (
            _is_protected_rel(rel_exp, normalized_protected)
            or not any(_matches_prefix(rel_exp, allow) for allow in normalized_allowed)
        ):
            out_of_scope.append(rel_exp)
            continue
        if _raw_rel_has_linked_component(raw_expected, root):
            if not inventory_error:
                inventory_error = f"Expected file traverses symlink or junction: {rel_exp}"
            out_of_scope.append(rel_exp)
            continue
        target = (root / rel_exp).resolve()
        if not target.is_relative_to(root) or target != (root / rel_exp) or not target.is_file():
            missing_expected.append(rel_exp)
        elif target.stat().st_size == 0:
            empty_expected.append(rel_exp)
        elif rel_exp.endswith(".py"):
            in_scope_expected_py.append(rel_exp)

    compile_errors: list[dict[str, str]] = []
    compiled_files: list[str] = []
    if compile_python and not inventory_error:
        blocked_set = set(protected_violations) | set(out_of_scope)
        py_targets = set(in_scope_expected_py) | set(in_scope_ignored_py)
        for rel in changed:
            if rel in blocked_set or not rel.endswith(".py"):
                continue
            cur_rel = root
            linked_rel = False
            for part in Path(rel).parts:
                cur_rel = cur_rel / part
                if _is_linked_node(cur_rel):
                    linked_rel = True
                    break
            if linked_rel:
                continue
            target = (root / rel).resolve()
            if target.is_relative_to(root) and target.is_file():
                py_targets.add(rel)
        for rel in sorted(py_targets):
            full = (root / rel).resolve()
            cache_path = Path(importlib.util.cache_from_source(str(full)))
            cache_linked = False
            if cache_path.is_relative_to(root):
                cur_cache = root
                for cpart in cache_path.relative_to(root).parts:
                    cur_cache = cur_cache / cpart
                    if _is_linked_node(cur_cache):
                        cache_linked = True
                        break
            else:
                cache_linked = True
            if cache_linked:
                if not inventory_error:
                    inventory_error = f"Python bytecode cache path for {rel!r} traverses a symlink or junction"
                compile_errors.append({"path": rel, "error": "bytecode cache traverses a symlink or junction"})
                continue
            try:
                py_compile.compile(str(full), doraise=True)
                compiled_files.append(rel)
            except py_compile.PyCompileError as exc:
                err_cls = str(
                    getattr(exc, "exc_type_name", None)
                    or type(getattr(exc, "exc_value", exc)).__name__
                )
                lineno = getattr(getattr(exc, "exc_value", None), "lineno", None)
                err_desc = f"{err_cls} at line {int(lineno)}" if isinstance(lineno, int) else err_cls
                compile_errors.append({"path": rel, "error": err_desc})

    if before_snapshot is None and baseline_commit is None and not inventory_error:
        inventory_error = "before_snapshot (and baseline_commit on Git checkouts) is required to certify scope and rule out committed edits or untracked deletions"
    elif before_snapshot is None and not inventory_error:
        inventory_error = "before_snapshot is required alongside baseline_commit to rule out pre-existing untracked or ignored file deletions"
    elif active_git_without_commit_baseline and baseline_commit is None and not inventory_error:
        inventory_error = "before_snapshot or baseline_commit is required to rule out committed edits (Git checkouts also require baseline_commit)"

    ok = not (
        inventory_error
        or protected_violations
        or out_of_scope
        or missing_expected
        or empty_expected
        or compile_errors
    )
    return {
        "ok": ok,
        "inventory_error": inventory_error,
        "changed_files": changed,
        "protected_violations": protected_violations,
        "out_of_scope": out_of_scope,
        "missing_expected": missing_expected,
        "empty_expected": empty_expected,
        "compiled_python_files": compiled_files,
        "compile_errors": compile_errors,
    }


def _validated_copy_ignore(root: Path, src_root: Path):
    protected_basenames = {p.strip("/").lower() for p in DEFAULT_PROTECTED_PATHS}

    def _ignore(directory: str, names: list[str]) -> set[str]:
        dir_path = Path(directory)
        ignored: set[str] = set()
        for name in names:
            candidate = dir_path / name
            if _is_linked_node(candidate):
                raise ValueError(f"Symlink or junction is not allowed inside staged inputs: {candidate}")
            if name.lower() in protected_basenames:
                ignored.add(name)
                continue
            cand_resolved = candidate.resolve()
            rel_ws_obj = cand_resolved.relative_to(root)
            rel_sel_obj = cand_resolved.relative_to(src_root)
            rel_workspace = rel_ws_obj.as_posix()
            rel_selected = rel_sel_obj.as_posix()
            if any(
                _matches_prefix(rel_workspace, prot, case_insensitive=True)
                or _matches_prefix(rel_selected, prot, case_insensitive=True)
                for prot in DEFAULT_PROTECTED_PATHS
            ) or any(part.lower() in protected_basenames for part in rel_ws_obj.parts + rel_sel_obj.parts):
                ignored.add(name)
        return ignored

    return _ignore


def stage_isolated_workspace(
    project_root: str | Path,
    *,
    copy_paths: list[str] | tuple[str, ...],
    scratch_dir: str | Path,
) -> Path:
    """Stage selected inputs into a fresh empty scratch directory, excluding `.research`/`.paper`/`.git` and symlinks."""
    if _has_any_linked_ancestor(project_root):
        raise ValueError("project_root must not be or traverse a symlink or junction")
    root = Path(project_root).resolve()
    if _has_any_linked_ancestor(scratch_dir):
        raise ValueError("scratch_dir must not be or traverse a symlink or junction")
    dest_root = Path(scratch_dir).resolve()
    if dest_root.is_symlink() or dest_root.is_relative_to(root) or root.is_relative_to(dest_root):
        raise ValueError("scratch_dir must be outside and disjoint from project_root")
    if dest_root.exists() and any(dest_root.iterdir()):
        raise ValueError("scratch_dir must be a fresh empty directory")
    dest_root.mkdir(parents=True, exist_ok=True)
    protected_names_lower = {p.strip("/").lower() for p in DEFAULT_PROTECTED_PATHS}
    for raw in copy_paths:
        rel = _normalize_rel(raw)
        rel_parts = Path(rel).parts if rel else ()
        if (
            not rel
            or rel.startswith("..")
            or any(_matches_prefix(rel, prot, case_insensitive=True) for prot in DEFAULT_PROTECTED_PATHS)
            or any(part.lower() in protected_names_lower for part in rel_parts)
        ):
            raise ValueError(f"Unsafe or protected staging path: {raw!r}")
        if _raw_rel_has_linked_component(raw, root):
            raise ValueError(f"Symlink or junction component is not allowed in staging path: {raw!r}")
        raw_path = root / rel
        for idx in range(len(rel_parts)):
            if _is_linked_node(root / Path(*rel_parts[: idx + 1])):
                raise ValueError(f"Symlink or junction component is not allowed in staging path: {rel}")
        src = raw_path.resolve()
        if not src.is_relative_to(root) or not src.exists():
            raise FileNotFoundError(f"Staging source does not exist cleanly inside project_root: {rel}")
        resolved_rel = src.relative_to(root).as_posix()
        resolved_parts = src.relative_to(root).parts
        if any(_matches_prefix(resolved_rel, prot, case_insensitive=True) for prot in DEFAULT_PROTECTED_PATHS) or any(
            part.lower() in {".research", ".paper", ".git"} for part in resolved_parts
        ):
            raise ValueError(f"Resolved staging path targets protected directory: {resolved_rel!r}")
        dst = (dest_root / rel).resolve()
        if not dst.is_relative_to(dest_root):
            raise ValueError(f"Unsafe staged destination: {rel}")
        if src.is_dir():
            shutil.copytree(
                src,
                dst,
                symlinks=False,
                ignore=_validated_copy_ignore(root, src),
                dirs_exist_ok=True,
            )
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    return dest_root


def dispose_candidate_paths(
    project_root: str | Path,
    *,
    paths: list[str] | tuple[str, ...],
    before_snapshot: dict[str, str] | None = None,
) -> dict[str, list[str]]:
    """Safely discard only positively identified newly created candidate files."""
    raw_root = Path(project_root)
    if _has_any_linked_ancestor(raw_root) or not raw_root.exists() or not raw_root.is_dir():
        return {"removed": [], "skipped": [_normalize_rel(raw) for raw in paths]}
    root = raw_root.resolve()
    normalized_before: set[str] | None = None
    unreadable_dirs: list[Path] = []
    incomplete_snapshot = False
    if before_snapshot is not None:
        normalized_before = set()
        for snap_key, snap_val in before_snapshot.items():
            key_str = str(snap_key).strip()
            if key_str.startswith("/"):
                continue
            is_unreadable_val = isinstance(snap_val, str) and snap_val.startswith(
                ("__unreadable__:", "__symlink_error__")
            )
            if key_str == "__walk_error__" or (is_unreadable_val and key_str in {"", "."}):
                incomplete_snapshot = True
                continue
            snap_rel = _normalize_rel(key_str)
            if not snap_rel or snap_rel == ".":
                continue
            try:
                resolved_snap = (root / snap_rel).resolve()
            except OSError:
                incomplete_snapshot = True
                continue
            if is_unreadable_val:
                unreadable_dirs.append(resolved_snap)
                continue
            normalized_before.add(os.path.normcase(str(resolved_snap)))
    removed: list[str] = []
    skipped: list[str] = []
    protected_subtree_names = {".git", "__pycache__", ".research", ".paper"}
    for raw in paths:
        rel = _normalize_rel(raw)
        if normalized_before is None or incomplete_snapshot or _raw_rel_has_linked_component(raw, root):
            skipped.append(rel)
            continue
        rel_parts = Path(rel).parts if rel else ()
        if (
            not rel
            or any(_matches_prefix(rel, p, case_insensitive=True) for p in DEFAULT_PROTECTED_PATHS)
            or any(part.lower() in protected_subtree_names for part in rel_parts)
        ):
            skipped.append(rel)
            continue
        cur = root
        has_link_component = _is_linked_node(cur)
        if not has_link_component:
            for part in rel_parts:
                cur = cur / part
                if _is_linked_node(cur):
                    has_link_component = True
                    break
        if has_link_component:
            skipped.append(rel)
            continue
        target = (root / rel).resolve()
        if not target.is_relative_to(root) or not target.exists():
            skipped.append(rel)
            continue
        if any(target == udir or target.is_relative_to(udir) for udir in unreadable_dirs):
            skipped.append(rel)
            continue
        canon_target = os.path.normcase(str(target))
        if canon_target in normalized_before:
            skipped.append(rel)
            continue
        try:
            canon_rel = target.relative_to(root).as_posix()
            canon_parts = target.relative_to(root).parts
        except ValueError:
            skipped.append(rel)
            continue
        if any(_matches_prefix(canon_rel, p, case_insensitive=True) for p in DEFAULT_PROTECTED_PATHS) or any(
            part.lower() in protected_subtree_names for part in canon_parts
        ):
            skipped.append(canon_rel)
            continue
        if target.is_file():
            target.unlink()
            removed.append(canon_rel)
        else:
            skipped.append(canon_rel)
    return {"removed": removed, "skipped": skipped}


def _is_linked_node(node: Path) -> bool:
    try:
        if node.is_symlink():
            return True
        st = node.lstat()
        if getattr(st, "st_file_attributes", 0) & 0x400:
            return True
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _reject_linked_or_raise_oserror(node: Path, symlink_msg: str) -> None:
    try:
        st = node.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & 0x400):
        raise ValueError(symlink_msg)
    try:
        if node.is_symlink():
            raise ValueError(symlink_msg)
    except OSError:
        pass


def _validated_research_dir(root: Path) -> Path:
    research_raw = root / ".research"
    _reject_linked_or_raise_oserror(research_raw, ".research symlink escaping or redirecting project_root is forbidden")
    research_res = research_raw.resolve()
    if research_res != research_raw or not research_res.is_relative_to(root):
        raise ValueError("Resolved .research directory escapes project_root")
    return research_res


def runs_dir_for_project(project_root: str | Path, project_id: str | None = None) -> Path:
    _check_no_linked_ancestor_or_raise_oserror(project_root)
    root = Path(project_root).resolve()
    research_res = _validated_research_dir(root)
    validated_pid = _validate_project_id(project_id)
    if validated_pid is not None:
        raw_candidate = root / ".research" / "projects" / validated_pid / "runs"
        for ancestor in (
            root / ".research" / "projects",
            root / ".research" / "projects" / validated_pid,
            raw_candidate,
        ):
            _reject_linked_or_raise_oserror(ancestor, f"Symlink in project runs hierarchy is forbidden: {ancestor}")
        expected = research_res / "projects" / validated_pid / "runs"
        candidate = raw_candidate.resolve()
    else:
        raw_candidate = root / ".research" / "runs"
        _reject_linked_or_raise_oserror(raw_candidate, f"Symlink in runs directory is forbidden: {raw_candidate}")
        expected = research_res / "runs"
        candidate = raw_candidate.resolve()
    if candidate != expected or not candidate.is_relative_to(research_res) or not candidate.is_relative_to(root):
        raise ValueError("Resolved runs directory escapes .research/ or project_root")
    return candidate


def _design_brief_for_project(project_root: str | Path, project_id: str | None = None) -> Path:
    if _has_any_linked_ancestor(project_root):
        raise ValueError("project_root must not be or traverse a symlink or junction")
    root = Path(project_root).resolve()
    research_res = _validated_research_dir(root)
    validated_pid = _validate_project_id(project_id)
    research_dir = root / ".research"
    if validated_pid is not None:
        projects_dir = research_dir / "projects"
        proj_dir = projects_dir / validated_pid
        for node in (projects_dir, proj_dir):
            if _is_linked_node(node):
                raise ValueError(f"Symlink in project directory is forbidden: {node}")
        expected_dir = research_res / "projects" / validated_pid
        brief = proj_dir / "design_brief.md"
    else:
        expected_dir = research_res
        brief = research_dir / "design_brief.md"
    if (
        _is_linked_node(brief)
        or brief.resolve().parent != expected_dir
        or not brief.resolve().is_relative_to(root)
    ):
        raise ValueError(f"design_brief.md escapes project_root: {brief}")
    return brief


def _is_valid_run_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_RUN_ID_RE.fullmatch(value)) and ".." not in value


def _load_run_receipts_with_digests(
    project_root: str | Path, project_id: str | None = None
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    validated_pid = _validate_project_id(project_id)
    fallback_runs_path = str(Path(project_root))
    try:
        _check_no_linked_ancestor_or_raise_oserror(project_root)
        root = Path(project_root).resolve()
        fallback_runs_path = str(
            root / ".research" / "projects" / validated_pid / "runs"
            if validated_pid is not None
            else root / ".research" / "runs"
        )
        runs_dir = runs_dir_for_project(project_root, validated_pid)
        runs_stat = runs_dir.stat()
    except FileNotFoundError:
        return [], {}
    except OSError as exc:
        return [
            {
                "run_id": "__ledger__",
                "_corrupt": f"runs directory is unreadable ({type(exc).__name__})",
                "_path": fallback_runs_path,
            }
        ], {}
    if not stat.S_ISDIR(runs_stat.st_mode):
        return [
            {
                "run_id": "__ledger__",
                "_corrupt": "runs path must be a directory",
                "_path": str(runs_dir),
            }
        ], {}
    try:
        runs_resolved = runs_dir.resolve()
        with os.scandir(runs_dir) as scan_it:
            json_paths = sorted(
                (runs_dir / entry.name for entry in scan_it if entry.name.lower().endswith(".json")),
                key=lambda p: p.name,
            )
    except OSError as exc:
        return [
            {
                "run_id": "__ledger__",
                "_corrupt": f"runs directory cannot be listed ({type(exc).__name__})",
                "_path": str(runs_dir),
            }
        ], {}
    receipts: list[dict[str, Any]] = []
    digests: dict[str, str] = {}
    stem_indices: dict[str, list[int]] = {}
    for path in json_paths:
        safe_stem = path.stem if _is_valid_run_id(path.stem) else "<invalid-run-id>"
        if _is_linked_node(path):
            receipts.append({"run_id": safe_stem, "_corrupt": "run receipt cannot be a symlink", "_path": str(path)})
        elif safe_stem == "<invalid-run-id>":
            receipts.append({"run_id": safe_stem, "_corrupt": "receipt filename is not a valid run_id", "_path": str(path)})
        elif not path.name.endswith(".json"):
            receipts.append(
                {
                    "run_id": safe_stem,
                    "_corrupt": "receipt filename must use lowercase '.json' extension",
                    "_path": str(path),
                }
            )
        else:
            try:
                resolved = path.resolve()
            except OSError as exc:
                receipts.append({"run_id": safe_stem, "_corrupt": f"unreadable receipt path ({type(exc).__name__})", "_path": str(path)})
            else:
                if not resolved.is_relative_to(runs_resolved) or not resolved.is_file():
                    receipts.append({"run_id": safe_stem, "_corrupt": "run receipt escapes runs directory", "_path": str(path)})
                else:
                    try:
                        raw_bytes = resolved.read_bytes()
                        digests[safe_stem] = hashlib.sha256(raw_bytes).hexdigest().lower()
                        parsed = json.loads(raw_bytes.decode("utf-8"))
                    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                        receipts.append(
                            {
                                "run_id": safe_stem,
                                "_corrupt": f"unreadable or invalid receipt JSON ({type(exc).__name__})",
                                "_path": str(path),
                            }
                        )
                    else:
                        if not isinstance(parsed, dict):
                            receipts.append({"run_id": safe_stem, "_corrupt": "receipt JSON must be an object", "_path": str(path)})
                        elif any(str(k).startswith("_") for k in parsed.keys()):
                            receipts.append(
                                {
                                    "run_id": safe_stem,
                                    "_corrupt": "receipt JSON contains reserved internal field",
                                    "_path": str(path),
                                }
                            )
                        elif parsed.get("run_id") != safe_stem:
                            receipts.append(
                                {
                                    "run_id": safe_stem,
                                    "_corrupt": f"receipt filename {path.name!r} does not match receipt run_id",
                                    "_path": str(path),
                                }
                            )
                        elif parsed.get("project_id") != validated_pid:
                            receipts.append(
                                {
                                    "run_id": safe_stem,
                                    "_corrupt": f"receipt project_id does not match expected project {validated_pid!r}",
                                    "_path": str(path),
                                }
                            )
                        else:
                            receipts.append(parsed)
        if safe_stem != "<invalid-run-id>":
            stem_indices.setdefault(safe_stem.casefold(), []).append(len(receipts) - 1)
    for idxs in stem_indices.values():
        if len(idxs) > 1:
            for r_idx in idxs:
                rec_entry = receipts[r_idx]
                dup_rid = str(rec_entry.get("run_id") or "<invalid-run-id>")
                digests.pop(dup_rid, None)
                receipts[r_idx] = {
                    "run_id": dup_rid,
                    "_corrupt": "duplicate run receipt entries in runs directory",
                    "_path": str(json_paths[r_idx]),
                }
    return receipts, digests


def load_run_receipts(project_root: str | Path, project_id: str | None = None) -> list[dict[str, Any]]:
    receipts, _digests = _load_run_receipts_with_digests(project_root, project_id)
    return receipts


_DEFAULT_LOAD_RUN_RECEIPTS = load_run_receipts


def record_run_receipt(
    project_root: str | Path,
    *,
    run_id: str,
    command_or_procedure: str,
    archetype: str | None = None,
    project_id: str | None = None,
    contribution_type: str | None = None,
    default_archetype: str | None = None,
    default_contribution_type: str | None = None,
    status: str = "completed",
    primary_endpoint: str | None = None,
    deviation_reason: str | None = None,
    classification: str | None = None,
    seed: int | str | None = None,
    n_repeats: int | None = None,
    delegate_model: str | None = None,
    experimental_model: str | None = None,
    prompt_sha256: str | None = None,
    environment_lock_sha256: str | None = None,
    script_path: str | None = None,
    inputs: list[dict[str, Any]] | None = None,
    controls: dict[str, Any] | None = None,
    outputs: list[dict[str, Any]] | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """Create or finalize an immutable-when-terminal Stage 5 run receipt under a lock."""
    if _has_any_linked_ancestor(project_root):
        raise ValueError("project_root must not be or traverse a symlink or junction")
    root = Path(project_root).resolve()
    validated_pid = _validate_project_id(project_id)
    if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id) or ".." in run_id:
        raise ValueError(f"Invalid run_id: {run_id!r}")
    cleaned_id = run_id

    runs_dir = runs_dir_for_project(root, validated_pid)
    runs_dir.mkdir(parents=True, exist_ok=True)
    receipt_path_raw = runs_dir / f"{cleaned_id}.json"
    if _is_linked_node(receipt_path_raw):
        raise ValueError(f"Run receipt path {cleaned_id!r} cannot be a symlink")
    destination = receipt_path_raw.resolve()
    if not destination.is_relative_to(runs_dir):
        raise ValueError(f"Unsafe run receipt path for {cleaned_id!r}")

    if inputs is not None and not isinstance(inputs, list):
        raise ValueError("inputs must be a list of objects")
    if outputs is not None and not isinstance(outputs, list):
        raise ValueError("outputs must be a list of objects")
    if controls is not None and not isinstance(controls, dict):
        raise ValueError("controls must be a mapping")

    validator = _load_receipt_validator()
    ledger_lock_base = runs_dir / ".run_ledger"
    ledger_lock_file = Path(f"{ledger_lock_base}.lock")
    if (
        _is_linked_node(ledger_lock_file)
        or _has_any_linked_ancestor(ledger_lock_file)
        or ledger_lock_file.resolve().parent != runs_dir
    ):
        raise ValueError("Run ledger lock path cannot be a symlink or traverse a linked path")
    with file_lock(ledger_lock_base):
        try:
            with os.scandir(runs_dir) as scan_it:
                ledger_names = [entry.name for entry in scan_it if entry.name.lower().endswith(".json")]
        except OSError as exc:
            raise ValueError(f"Unable to inspect run ledger directory ({type(exc).__name__})") from exc
        target_name = f"{cleaned_id}.json"
        cleaned_cf = cleaned_id.casefold()
        for entry_name in ledger_names:
            if entry_name == target_name:
                continue
            if entry_name[:-5].casefold() == cleaned_cf:
                raise ValueError(
                    f"Run receipt {cleaned_id!r} collides case-insensitively with an existing run receipt in ledger"
                )
        prior_started_at: str | None = None
        prior_git_commit: str | None = None
        prior_git_dirty: bool | None = None
        existing_doc: dict[str, Any] | None = None
        if destination.exists():
            try:
                existing_doc = json.loads(destination.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"Existing run receipt {cleaned_id!r} is unreadable") from exc
            if not isinstance(existing_doc, dict) or existing_doc.get("run_id") != cleaned_id:
                raise ValueError(f"Existing run receipt {cleaned_id!r} has invalid object or mismatched run_id")
            if any(str(k).startswith("_") for k in existing_doc.keys()):
                raise ValueError(f"Existing run receipt {cleaned_id!r} contains reserved internal field")
            if existing_doc.get("project_id") != validated_pid:
                raise ValueError(
                    f"Existing run receipt {cleaned_id!r} belongs to a different project (expected {validated_pid!r})"
                )
            existing_exec_obj = existing_doc.get("execution")
            existing_rev_obj = existing_doc.get("design_revision")
            if not isinstance(existing_exec_obj, dict):
                raise ValueError(f"Existing run receipt {cleaned_id!r} has invalid execution metadata")
            if not isinstance(existing_rev_obj, dict):
                raise ValueError(f"Existing run receipt {cleaned_id!r} has invalid design_revision metadata")
            existing_errs = sorted(validator.iter_errors(existing_doc), key=lambda err: list(err.path))
            if existing_errs:
                raise ValueError(
                    f"Existing run receipt {cleaned_id!r} failed schema validation: {safe_schema_error_message(existing_errs[0])}"
                )
            existing_exec = existing_exec_obj
            expected_brief_path_pre = _design_brief_for_project(root, validated_pid).resolve()
            expected_brief_rel_pre = (
                expected_brief_path_pre.relative_to(root).as_posix()
                if expected_brief_path_pre.is_relative_to(root)
                else None
            )
            existing_brief_path = existing_rev_obj.get("brief_path")
            if existing_brief_path is not None:
                try:
                    norm_existing_brief = _validate_rel_member_path(
                        existing_brief_path, "existing receipt design_revision.brief_path", root
                    )
                except ValueError as exc:
                    raise ValueError(
                        f"Existing run receipt {cleaned_id!r} has invalid design_revision.brief_path"
                    ) from exc
                if expected_brief_rel_pre is not None and (
                    existing_brief_path != expected_brief_rel_pre
                    or norm_existing_brief != expected_brief_rel_pre
                ):
                    raise ValueError(
                        f"Existing run receipt {cleaned_id!r} references unexpected brief_path "
                        f"(expected {expected_brief_rel_pre!r})"
                    )
            elif existing_rev_obj.get("classification") == "confirmatory":
                raise ValueError(
                    f"Existing confirmatory run receipt {cleaned_id!r} is missing design_revision.brief_path"
                )
            raw_existing_sp = existing_exec.get("script_path")
            if raw_existing_sp is not None:
                try:
                    norm_sp = _validate_rel_member_path(
                        raw_existing_sp, "existing receipt execution.script_path", root
                    )
                except ValueError as exc:
                    raise ValueError(
                        f"Existing run receipt {cleaned_id!r} has invalid execution.script_path"
                    ) from exc
                if raw_existing_sp != norm_sp:
                    raise ValueError(
                        f"Existing run receipt {cleaned_id!r} has non-canonical execution.script_path"
                    )
            for io_group in ("inputs", "outputs"):
                for entry in existing_doc.get(io_group) or []:
                    if not isinstance(entry, dict):
                        raise ValueError(f"Existing run receipt {cleaned_id!r} has invalid {io_group} entry")
                    raw_io_path = entry.get("path")
                    try:
                        norm_io = _validate_rel_member_path(
                            raw_io_path, f"existing receipt {io_group}[].path", root, project_id=validated_pid
                        )
                    except ValueError as exc:
                        raise ValueError(
                            f"Existing run receipt {cleaned_id!r} has invalid {io_group}[].path"
                        ) from exc
                    if raw_io_path != norm_io:
                        raise ValueError(
                            f"Existing run receipt {cleaned_id!r} has non-canonical {io_group}[].path"
                        )
            existing_status = str(existing_exec.get("status") or "")
            if existing_status in _TERMINAL_RUN_STATUSES:
                raise ValueError(
                    f"Run receipt {cleaned_id!r} is already finalized ({existing_status}); record retries under a new run_id"
                )
            if existing_status != "started":
                raise ValueError(
                    f"Existing run receipt {cleaned_id!r} has non-updatable status"
                )
            prior_started_at = existing_exec.get("started_at")
            prior_git_commit = existing_exec.get("git_commit")
            prior_git_dirty = existing_exec.get("git_dirty")

        resolved_inputs: list[dict[str, Any]] = []
        for entry in inputs or []:
            if not isinstance(entry, dict):
                raise ValueError("Each entry in inputs must be an object")
            item = deepcopy(dict(entry))
            rel = _validate_rel_member_path(item.get("path"), "inputs[].path", root, project_id=validated_pid)
            item["path"] = rel
            candidate = (root / rel).resolve()
            if candidate.exists() and not candidate.is_file():
                raise ValueError(f"Run input path must be a regular file, not a directory: {rel!r}")
            if candidate.is_file():
                actual_sha = _file_sha256(candidate)
                if item.get("sha256") and str(item["sha256"]).lower() != actual_sha.lower():
                    raise ValueError(f"Supplied sha256 mismatch for input {rel!r}")
                item["sha256"] = actual_sha
            elif item.get("sha256"):
                raise ValueError(f"Cannot record supplied sha256 for absent input file {rel!r}")
            else:
                raise ValueError(f"Run input file does not exist (cannot compute sha256): {rel!r}")
            resolved_inputs.append(item)

        script_rel: str | None = None
        script_sha: str | None = None
        if script_path is not None:
            script_rel = _validate_rel_member_path(script_path, "script_path", root, project_id=validated_pid)
            script_raw = root / script_rel
            if script_raw.is_symlink():
                raise ValueError(f"script_path cannot be a symlink: {script_path!r}")
            script_full = script_raw.resolve()
            if not script_full.is_relative_to(root):
                raise ValueError(f"script_path escapes project_root: {script_path!r}")
            if not script_full.is_file():
                raise ValueError(
                    f"script_path does not exist as a file under project_root: {script_path!r}"
                )
            script_sha = _file_sha256(script_full)

        brief_path = _design_brief_for_project(root, validated_pid)
        brief_info = check_design_brief_readiness(brief_path, target_stage="confirmatory")
        brief_sha = brief_info.get("sha256")
        brief_status = brief_info.get("status") if brief_info.get("exists") else None
        expected_brief_rel = (
            brief_path.resolve().relative_to(root).as_posix()
            if brief_path.resolve().is_relative_to(root)
            else None
        )
        brief_rel = expected_brief_rel if brief_info.get("exists") else None

        def _norm_input_sigs(items: Any) -> list[tuple[Any, ...]]:
            if not isinstance(items, list):
                return []
            sigs: list[tuple[Any, ...]] = []
            for it in items:
                if isinstance(it, dict):
                    raw_p = it.get("path")
                    if (
                        isinstance(raw_p, str)
                        and raw_p == raw_p.strip()
                        and not any(c in raw_p for c in ("\r", "\n", "\x00"))
                    ):
                        norm_p: Any = _normalize_rel(raw_p)
                    else:
                        norm_p = raw_p
                    sigs.append(
                        (
                            _canonical_sort_val(norm_p),
                            _canonical_sort_val(it.get("sha256")),
                            _canonical_sort_val(it.get("split_role")),
                            _canonical_sort_val(it.get("entity_key")),
                            _canonical_sort_val(it.get("temporal_cutoff")),
                        )
                    )
            return sorted(sigs)

        def _norm_control_sigs(ctrl: Any) -> list[tuple[str, Any]]:
            if not isinstance(ctrl, dict):
                return []
            return sorted((str(k), _canonical_sort_val(v)) for k, v in ctrl.items() if k != "outcome_polarity")

        current_input_sigs = _norm_input_sigs(resolved_inputs)
        current_control_sigs = _norm_control_sigs(controls)
        all_loaded = load_run_receipts(root, validated_pid)
        existing = [
            r
            for r in all_loaded
            if not r.get("_corrupt") and not list(validator.iter_errors(r))
        ]
        prior_confirm = [
            r
            for r in existing
            if isinstance(r.get("design_revision"), dict)
            and r["design_revision"].get("classification") == "confirmatory"
            and r.get("run_id") != cleaned_id
        ]
        peer_receipts = [r for r in all_loaded if r.get("run_id") != cleaned_id]
        peer_verification = _verify_loaded_receipts(
            root,
            validated_pid,
            peer_receipts,
            validator=validator,
            strict=True,
        )
        has_invalid_peer = not peer_verification["ok"]
        has_invalid_prior_confirm = any(
            (r["design_revision"].get("brief_path") or None) != expected_brief_rel
            or not r["design_revision"].get("brief_sha256")
            for r in prior_confirm
        )
        # Latest confirmatory baseline by recorded_at/plan_version
        baseline = (
            max(prior_confirm, key=lambda r: (_safe_plan_version(r), str(r.get("recorded_at") or "")))
            if prior_confirm
            else None
        )
        inferred_plan_version = 1
        deviated = False
        started_exploratory = False
        started_classification: str | None = None
        confirmed_brief_upgrade = False
        is_closing_started = (
            existing_doc is not None
            and isinstance(existing_doc.get("execution"), dict)
            and str(existing_doc["execution"].get("status") or "") == "started"
        )
        if is_closing_started:
            assert existing_doc is not None
            effective_archetype = archetype if archetype is not None else existing_doc.get("archetype")
            effective_contribution_type = (
                contribution_type if contribution_type is not None else existing_doc.get("contribution_type")
            )
            s_rev = existing_doc["design_revision"] if isinstance(existing_doc.get("design_revision"), dict) else {}
            s_exec = existing_doc["execution"] if isinstance(existing_doc.get("execution"), dict) else {}
            started_classification = str(s_rev.get("classification") or "").strip() or None
            started_exploratory = started_classification == "exploratory"
            same_started_plan = (
                effective_archetype == existing_doc.get("archetype")
                and effective_contribution_type == existing_doc.get("contribution_type")
                and (s_rev.get("brief_path") or None) == brief_rel
                and s_rev.get("brief_sha256") == brief_sha
                and s_rev.get("primary_endpoint") == primary_endpoint
                and s_exec.get("command_or_procedure") == command_or_procedure
                and s_exec.get("prompt_sha256") == prompt_sha256
                and s_exec.get("experimental_model") == experimental_model
                and (s_exec.get("script_path") or None) == script_rel
                and s_exec.get("script_sha256") == script_sha
                and s_exec.get("environment_lock_sha256") == environment_lock_sha256
                and s_exec.get("seed") == seed
                and s_exec.get("n_repeats") == n_repeats
                and _norm_input_sigs(existing_doc.get("inputs")) == current_input_sigs
                and _norm_control_sigs(existing_doc.get("controls")) == current_control_sigs
            )
            if not same_started_plan:
                deviated = True
                max_ver = max([_safe_plan_version(r) for r in existing] or [1])
                inferred_plan_version = max_ver + 1
            else:
                inferred_plan_version = _safe_plan_version(existing_doc)
        else:
            effective_archetype = (
                archetype
                if archetype is not None
                else (default_archetype if default_archetype is not None else "empirical")
            )
            effective_contribution_type = (
                contribution_type if contribution_type is not None else default_contribution_type
            )

        if not is_closing_started and baseline is not None:
            b_rev = baseline["design_revision"] if isinstance(baseline.get("design_revision"), dict) else {}
            b_exec = baseline["execution"] if isinstance(baseline.get("execution"), dict) else {}
            same_brief_sha = b_rev.get("brief_sha256") == brief_sha
            valid_baseline_brief_path = (b_rev.get("brief_path") or None) == brief_rel
            same_endpoint = b_rev.get("primary_endpoint") == primary_endpoint
            same_proc = (
                baseline.get("archetype") == effective_archetype
                and baseline.get("contribution_type") == effective_contribution_type
                and b_exec.get("command_or_procedure") == command_or_procedure
                and b_exec.get("prompt_sha256") == prompt_sha256
                and b_exec.get("experimental_model") == experimental_model
                and (b_exec.get("script_path") or None) == script_rel
                and b_exec.get("script_sha256") == script_sha
                and b_exec.get("environment_lock_sha256") == environment_lock_sha256
                and b_exec.get("seed") == seed
                and b_exec.get("n_repeats") == n_repeats
                and _norm_input_sigs(baseline.get("inputs")) == current_input_sigs
                and _norm_control_sigs(baseline.get("controls")) == current_control_sigs
            )
            if not same_brief_sha:
                max_ver = max([_safe_plan_version(r) for r in existing] or [1])
                if (
                    not started_exploratory
                    and valid_baseline_brief_path
                    and classification == "confirmatory"
                    and brief_info.get("ready_for_confirmatory")
                    and brief_status in APPROVED_BRIEF_STATUSES
                ):
                    confirmed_brief_upgrade = True
                    inferred_plan_version = max_ver + 1
                else:
                    deviated = True
                    inferred_plan_version = max_ver + 1
            elif not (valid_baseline_brief_path and same_endpoint and same_proc):
                deviated = True
                max_ver = max([_safe_plan_version(r) for r in existing] or [1])
                inferred_plan_version = max_ver + 1
            else:
                inferred_plan_version = _safe_plan_version(baseline)

        if started_exploratory:
            if classification == "confirmatory":
                raise ValueError(
                    "Cannot promote an exploratory started run to confirmatory"
                )
            inferred_class = "exploratory"
        elif deviated:
            if classification == "confirmatory":
                raise ValueError(
                    "Cannot mark deviated run confirmatory without a separately confirmed brief revision"
                )
            inferred_class = "exploratory"
        elif has_invalid_peer or has_invalid_prior_confirm:
            if classification == "confirmatory":
                raise ValueError(
                    "Cannot record confirmatory run while corrupt or invalid receipts exist in run ledger"
                )
            inferred_class = "exploratory"
        elif confirmed_brief_upgrade:
            inferred_class = "confirmatory"
        else:
            inferred_class = classification or started_classification or (
                "confirmatory" if brief_info.get("ready_for_confirmatory") else "exploratory"
            )
            if inferred_class == "confirmatory" and not brief_info.get("ready_for_confirmatory"):
                if classification == "confirmatory":
                    raise ValueError(
                        "Confirmatory run classification requires a confirmatory-ready design_brief.md"
                    )
                inferred_class = "exploratory"

        sampled_git_commit: str | None = None
        sampled_git_dirty: bool | None = None
        try:
            git_head = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            git_head = None
        if git_head is not None and git_head.returncode == 0:
            sampled_git_commit = git_head.stdout.strip()
            lock_rel = (runs_dir / ".run_ledger.lock").relative_to(root).as_posix()
            status_ok, status_entries, _status_err = _git_status_entries(root)
            dirty_entries = [
                (code, rel)
                for code, rel in status_entries
                if code != "!!" and not (code == "??" and rel == lock_rel)
            ]
            sampled_git_dirty = bool(dirty_entries) if status_ok else None

        exec_git_commit = prior_git_commit if is_closing_started else sampled_git_commit
        exec_git_dirty = prior_git_dirty if is_closing_started else sampled_git_dirty

        resolved_outputs: list[dict[str, Any]] = []
        for entry in outputs or []:
            if not isinstance(entry, dict):
                raise ValueError("Each entry in outputs must be an object")
            item = deepcopy(dict(entry))
            rel = _validate_rel_member_path(item.get("path"), "outputs[].path", root, project_id=validated_pid)
            item["path"] = rel
            candidate = (root / rel).resolve()
            if candidate.exists() and not candidate.is_file():
                raise ValueError(f"Run input path must be a regular file, not a directory: {rel!r}")
            if candidate.is_file():
                actual_sha = _file_sha256(candidate)
                if item.get("sha256") and str(item["sha256"]).lower() != actual_sha.lower():
                    raise ValueError(f"Supplied sha256 mismatch for output {rel!r}")
                item["sha256"] = actual_sha
            elif item.get("sha256"):
                raise ValueError(f"Cannot record supplied sha256 for absent output file {rel!r}")
            elif status != "started":
                raise ValueError(f"Terminal ({status}) run output file does not exist (cannot compute sha256): {rel!r}")
            resolved_outputs.append(item)

        now_iso = _utc_now()
        execution_block: dict[str, Any] = {
            "status": status,
            "started_at": prior_started_at or now_iso,
            "finished_at": now_iso if status in _TERMINAL_RUN_STATUSES else None,
            "command_or_procedure": command_or_procedure,
            "git_commit": exec_git_commit,
            "git_dirty": exec_git_dirty,
            "script_path": script_rel,
            "script_sha256": script_sha,
            "environment_lock_sha256": environment_lock_sha256,
            "seed": seed,
            "n_repeats": n_repeats,
            "delegate_model": delegate_model,
            "experimental_model": experimental_model,
            "prompt_sha256": prompt_sha256,
        }
        if is_closing_started:
            execution_block["closing_git_commit"] = sampled_git_commit
            execution_block["closing_git_dirty"] = sampled_git_dirty
        receipt: dict[str, Any] = {
            "schema_version": "1.0",
            "run_id": cleaned_id,
            "project_id": validated_pid,
            "archetype": effective_archetype,
            "contribution_type": effective_contribution_type,
            "design_revision": {
                "brief_path": brief_rel,
                "brief_sha256": brief_sha,
                "brief_status": brief_status,
                "plan_version": inferred_plan_version,
                "classification": inferred_class,
                "primary_endpoint": primary_endpoint,
                "deviation_reason": deviation_reason,
            },
            "execution": execution_block,
            "inputs": resolved_inputs,
            "controls": dict(controls or {}),
            "outputs": resolved_outputs,
            "notes": notes,
            "recorded_at": now_iso,
        }

        validator = _load_receipt_validator()
        errors = sorted(validator.iter_errors(receipt), key=lambda err: list(err.path))
        if errors:
            raise ValueError(f"Invalid run receipt {cleaned_id}: {safe_schema_error_message(errors[0])}")

        fd, tmp_name = tempfile.mkstemp(prefix=f".{cleaned_id}.", suffix=".tmp", dir=runs_dir)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(receipt, indent=2, ensure_ascii=False) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, destination)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    return {
        "ok": True,
        "receipt_path": destination.relative_to(root).as_posix(),
        "receipt": receipt,
    }


def _summarize_loaded_receipts(
    receipts: list[dict[str, Any]],
    *,
    validator: Draft202012Validator,
) -> dict[str, Any]:
    total = len(receipts)
    corrupt = 0
    valid: list[dict[str, Any]] = []
    for r in receipts:
        if not isinstance(r, dict) or r.get("_corrupt") or list(validator.iter_errors(r)):
            corrupt += 1
            continue
        valid.append(r)

    def _d(rec: dict[str, Any], key: str) -> dict[str, Any]:
        val = rec.get(key)
        return val if isinstance(val, dict) else {}

    completed = sum(1 for r in valid if _d(r, "execution").get("status") == "completed")
    failed = sum(1 for r in valid if _d(r, "execution").get("status") in {"failed", "abandoned"})
    null_or_falsified = sum(
        1 for r in valid if _d(r, "controls").get("outcome_polarity") in {"null", "falsified"}
    )
    confirmatory = sum(
        1 for r in valid if _d(r, "design_revision").get("classification") == "confirmatory"
    )
    exploratory = sum(
        1 for r in valid if _d(r, "design_revision").get("classification") == "exploratory"
    )
    return {
        "total_attempts": total,
        "corrupt_receipts": corrupt,
        "completed_attempts": completed,
        "failed_attempts": failed,
        "null_or_falsified_attempts": null_or_falsified,
        "confirmatory_attempts": confirmatory,
        "exploratory_attempts": exploratory,
    }


def summarize_trial_ledger(project_root: str | Path, *, project_id: str | None = None) -> dict[str, Any]:
    receipts = load_run_receipts(project_root, project_id)
    return _summarize_loaded_receipts(receipts, validator=_load_receipt_validator())


def safe_schema_error_message(err: Any, path_str: str | None = None) -> str:
    """Format a Draft202012 ValidationError without echoing instance values or private prose."""
    validator_name = str(getattr(err, "validator", "") or "")
    if validator_name in {"anyOf", "oneOf", "allOf"}:
        loc = path_str or ("$" + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in getattr(err, "absolute_path", ())))
        return f"failed {validator_name} schema constraint at {loc}"
    if validator_name == "required":
        msg = str(getattr(err, "message", "") or "")
        if "is a required property" in msg:
            return msg
        return "missing required property"
    if validator_name == "type":
        expected = getattr(err, "validator_value", None)
        return f"value is not of type {expected!r}"
    if validator_name == "enum":
        return f"value is not one of allowed options: {getattr(err, 'validator_value', None)!r}"
    if validator_name == "minProperties":
        return f"object has fewer than {getattr(err, 'validator_value', None)} properties"
    if validator_name == "additionalProperties":
        inst = getattr(err, "instance", None)
        schema = getattr(err, "schema", None)
        if isinstance(inst, dict) and isinstance(schema, dict):
            allowed = set((schema.get("properties") or {}).keys())
            extra = sorted(str(k) for k in inst.keys() if k not in allowed)
            if extra:
                return f"unexpected additional properties: {', '.join(extra[:5])}"
        return "unexpected additional properties"
    return f"failed schema '{validator_name or 'constraint'}' validation"


def _safe_short_ref(value: Any, *, limit: int = 120) -> str:
    """Return a clean single-line reference string or '<invalid>' without echoing prose."""
    if not isinstance(value, str):
        return "<invalid>"
    if len(value) > limit or any(ch in value for ch in ("\r", "\n", "\x00")):
        return "<invalid>"
    return value


def _verify_loaded_receipts(
    root: Path,
    validated_pid: str | None,
    receipts: list[dict[str, Any]],
    *,
    validator: Draft202012Validator,
    strict: bool = False,
) -> dict[str, Any]:
    """Verify loaded Stage 5 receipts against schema, canonical paths, hashes, and brief bindings."""
    warnings: list[str] = []
    errors: list[str] = []
    failed_run_ids: set[str] = set()
    warned_run_ids: set[str] = set()

    def _receipt_path_error(rel_val: str, field_lbl: str, rid: str) -> str | None:
        parts = Path(rel_val).parts
        if validated_pid is not None and parts and parts[0].lower() == ".research":
            if not (
                len(parts) >= 3
                and parts[1].lower() == "projects"
                and parts[2] == validated_pid
            ):
                return f"run {rid!r} {field_lbl} references outside project .research/ scope"
        cur = root
        for part in parts:
            cur = cur / part
            if _is_linked_node(cur):
                return f"run {rid!r} {field_lbl} must not traverse a symlink or junction"
        resolved = (root / rel_val).resolve()
        if not resolved.is_relative_to(root) or resolved != (root / rel_val):
            return f"run {rid!r} {field_lbl} escapes project root"
        return None

    for receipt in receipts:
        raw_rid = receipt.get("run_id")
        run_id = (
            raw_rid
            if isinstance(raw_rid, str) and _RUN_ID_RE.fullmatch(raw_rid) and ".." not in raw_rid
            else "<invalid-run-id>"
        )
        if receipt.get("_corrupt"):
            detail = receipt["_corrupt"]
            msg = f"run receipt {run_id!r} is invalid/corrupt ({detail})" if isinstance(detail, str) else f"run receipt {run_id!r} is corrupt JSON"
            errors.append(msg)
            failed_run_ids.add(run_id)
            continue
        schema_errors = sorted(validator.iter_errors(receipt), key=lambda err: list(err.path))
        if schema_errors:
            errors.append(f"run receipt {run_id!r} failed schema: {safe_schema_error_message(schema_errors[0])}")
            failed_run_ids.add(run_id)
            continue
        exec_status = str((receipt.get("execution") or {}).get("status") or "")
        for io_group, label in (("inputs", "input"), ("outputs", "output")):
            for idx, item in enumerate(receipt.get(io_group) or []):
                if not isinstance(item, dict):
                    errors.append(f"run {run_id!r} {label} entry must be an object")
                    failed_run_ids.add(run_id)
                    continue
                raw_rel = item.get("path")
                expected_sha = item.get("sha256")
                if not isinstance(raw_rel, str) or not raw_rel.strip():
                    errors.append(f"run {run_id!r} {label} is missing a non-empty relative path")
                    failed_run_ids.add(run_id)
                    continue
                if raw_rel != raw_rel.strip() or any(ch in raw_rel for ch in ("\r", "\n", "\x00")):
                    errors.append(f"run {run_id!r} {label} path must not contain leading/trailing whitespace or newlines")
                    failed_run_ids.add(run_id)
                    continue
                if raw_rel.endswith(("/", "\\")):
                    errors.append(f"run {run_id!r} {label} path must name a file, not a directory path ending with a slash")
                    failed_run_ids.add(run_id)
                    continue
                if raw_rel.startswith(("/", "\\")) or Path(raw_rel).is_absolute() or Path(raw_rel).anchor:
                    errors.append(f"run {run_id!r} {label} path must be relative to project root")
                    failed_run_ids.add(run_id)
                    continue
                rel = _normalize_rel(raw_rel)
                if not rel or rel == "." or rel != raw_rel:
                    errors.append(f"run {run_id!r} {label} path must be a canonical relative file path inside project root")
                    failed_run_ids.add(run_id)
                    continue
                path_err = _receipt_path_error(rel, label, run_id)
                if path_err:
                    errors.append(path_err)
                    failed_run_ids.add(run_id)
                    continue
                target = (root / rel).resolve()
                is_pending_started_output = (
                    exec_status == "started" and io_group == "outputs" and not expected_sha
                )
                if not target.is_relative_to(root):
                    errors.append(f"run {run_id!r} {io_group}[{idx}] escapes project root")
                    failed_run_ids.add(run_id)
                elif target.exists() and not target.is_file():
                    errors.append(f"run {run_id!r} {io_group}[{idx}] must name a file, not a directory")
                    failed_run_ids.add(run_id)
                elif not target.is_file():
                    if is_pending_started_output:
                        warnings.append(f"in-progress run {run_id!r} pending output {io_group}[{idx}] not yet written")
                        warned_run_ids.add(run_id)
                    else:
                        errors.append(f"run {run_id!r} {io_group}[{idx}] is missing on disk")
                        failed_run_ids.add(run_id)
                elif expected_sha:
                    try:
                        actual_sha = _file_sha256(target).lower()
                    except OSError as exc:
                        errors.append(f"run {run_id!r} {io_group}[{idx}] is unreadable ({type(exc).__name__})")
                        failed_run_ids.add(run_id)
                    else:
                        if actual_sha != str(expected_sha).lower():
                            errors.append(f"run {run_id!r} {io_group}[{idx}] sha256 mismatch")
                            failed_run_ids.add(run_id)
                elif strict and not expected_sha:
                    if is_pending_started_output:
                        warnings.append(f"in-progress run {run_id!r} pending output {io_group}[{idx}] lacks a sha256 digest yet")
                        warned_run_ids.add(run_id)
                    else:
                        errors.append(f"run {run_id!r} {io_group}[{idx}] lacks a sha256 digest")
                        failed_run_ids.add(run_id)

        exec_meta = receipt.get("execution") or {}
        raw_sp = exec_meta.get("script_path")
        if raw_sp is not None:
            if not isinstance(raw_sp, str) or not raw_sp.strip():
                errors.append(f"run {run_id!r} script_path must be a non-empty relative path string")
                failed_run_ids.add(run_id)
            else:
                if raw_sp != raw_sp.strip() or any(ch in raw_sp for ch in ("\r", "\n", "\x00")):
                    errors.append(f"run {run_id!r} script_path must not contain leading/trailing whitespace or newlines")
                    failed_run_ids.add(run_id)
                elif raw_sp.endswith(("/", "\\")):
                    errors.append(f"run {run_id!r} script_path must name a file, not a directory path ending with a slash")
                    failed_run_ids.add(run_id)
                elif raw_sp.startswith(("/", "\\")) or Path(raw_sp).is_absolute() or Path(raw_sp).anchor:
                    errors.append(f"run {run_id!r} script_path must be relative to project root")
                    failed_run_ids.add(run_id)
                else:
                    sp_rel = _normalize_rel(raw_sp)
                    if not sp_rel or sp_rel == "." or sp_rel != raw_sp:
                        errors.append(f"run {run_id!r} script_path must be a canonical relative file path inside project root")
                        failed_run_ids.add(run_id)
                    else:
                        sp_err = _receipt_path_error(sp_rel, "script_path", run_id)
                        if sp_err:
                            errors.append(sp_err)
                            failed_run_ids.add(run_id)
                        else:
                            sp_target = (root / sp_rel).resolve()
                            expected_sp_sha = exec_meta.get("script_sha256")
                            if not sp_target.is_relative_to(root):
                                errors.append(f"run {run_id!r} script_path escapes project root")
                                failed_run_ids.add(run_id)
                            elif not sp_target.is_file():
                                errors.append(f"run {run_id!r} script_path is missing on disk")
                                failed_run_ids.add(run_id)
                            elif expected_sp_sha:
                                try:
                                    actual_sp_sha = _file_sha256(sp_target).lower()
                                except OSError as exc:
                                    errors.append(
                                        f"run {run_id!r} script_path is unreadable ({type(exc).__name__})"
                                    )
                                    failed_run_ids.add(run_id)
                                else:
                                    if actual_sp_sha != str(expected_sp_sha).lower():
                                        errors.append(f"run {run_id!r} script_path script_sha256 mismatch")
                                        failed_run_ids.add(run_id)
                            elif not expected_sp_sha:
                                errors.append(f"run {run_id!r} script_path lacks script_sha256")
                                failed_run_ids.add(run_id)
        if exec_meta.get("git_dirty"):
            warnings.append(f"run {run_id!r} was recorded on a dirty working tree")
            warned_run_ids.add(run_id)
        rev = receipt.get("design_revision") or {}
        try:
            canonical_brief = _design_brief_for_project(root, validated_pid)
            canonical_brief_resolved = canonical_brief.resolve()
        except (ValueError, OSError) as exc:
            errors.append(
                f"run {run_id!r} design_brief path is unreadable or invalid ({type(exc).__name__})"
            )
            failed_run_ids.add(run_id)
            continue
        expected_brief_rel = (
            canonical_brief_resolved.relative_to(root).as_posix()
            if canonical_brief_resolved.is_relative_to(root)
            else None
        )
        stored_brief_path = rev.get("brief_path")
        if stored_brief_path is not None and expected_brief_rel is not None and stored_brief_path != expected_brief_rel:
            errors.append(
                f"run {run_id!r} references unexpected brief_path (expected {expected_brief_rel!r})"
            )
            failed_run_ids.add(run_id)
        if rev.get("classification") == "confirmatory":
            if strict and expected_brief_rel is not None and not stored_brief_path:
                errors.append(f"confirmatory run {run_id!r} lacks brief_path")
                failed_run_ids.add(run_id)
            if not rev.get("brief_sha256"):
                errors.append(f"confirmatory run {run_id!r} lacks brief_sha256")
                failed_run_ids.add(run_id)
            if strict and exec_meta.get("status") == "completed" and not (receipt.get("inputs") or receipt.get("outputs")):
                errors.append(f"confirmatory run {run_id!r} must bind inputs or outputs")
                failed_run_ids.add(run_id)
            try:
                brief_info = check_design_brief_readiness(canonical_brief, target_stage="confirmatory")
            except (ValueError, OSError) as exc:
                errors.append(
                    f"confirmatory run {run_id!r} design_brief is unreadable ({type(exc).__name__})"
                )
                failed_run_ids.add(run_id)
                continue
            if rev.get("brief_sha256") and brief_info.get("sha256") and rev["brief_sha256"] != brief_info["sha256"]:
                warnings.append(f"run {run_id!r} references an older design_brief revision")
                warned_run_ids.add(run_id)
            if strict and not brief_info.get("ready_for_confirmatory"):
                errors.append(
                    f"confirmatory run {run_id!r} lacks a confirmatory-ready design_brief"
                )
                failed_run_ids.add(run_id)

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "failed_run_ids": sorted(failed_run_ids),
        "warned_run_ids": sorted(warned_run_ids),
    }


def verify_run_receipts(
    project_root: str | Path,
    *,
    project_id: str | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Verify portable Stage 5 run receipts on disk (schema + output/input hashes + confirmatory binding)."""
    validated_pid = _validate_project_id(project_id)
    unreadable_root_err: OSError | None = None
    try:
        _check_no_linked_ancestor_or_raise_oserror(project_root)
        root = Path(project_root).resolve()
    except FileNotFoundError:
        root = Path(project_root)
    except OSError as exc:
        root = Path(project_root)
        unreadable_root_err = exc
    if unreadable_root_err is not None:
        receipts = [
            {
                "run_id": "__ledger__",
                "_corrupt": f"project root is unreadable ({type(unreadable_root_err).__name__})",
                "_path": str(root),
            }
        ]
        receipt_digests: dict[str, str] = {}
    elif load_run_receipts is _DEFAULT_LOAD_RUN_RECEIPTS:
        receipts, receipt_digests = _load_run_receipts_with_digests(root, validated_pid)
    else:
        receipts = load_run_receipts(root, validated_pid)
        receipt_digests = {}
    validator = _load_receipt_validator()
    result = _verify_loaded_receipts(root, validated_pid, receipts, validator=validator, strict=strict)
    ledger = _summarize_loaded_receipts(receipts, validator=validator)
    return {
        "ok": result["ok"],
        "errors": result["errors"],
        "warnings": result["warnings"],
        "failed_run_ids": result["failed_run_ids"],
        "warned_run_ids": result["warned_run_ids"],
        "trial_ledger": ledger,
        "receipts": receipts,
        "receipt_digests": receipt_digests,
    }
