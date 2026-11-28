"""Lightweight readiness and provenance inspection for `.research/design_brief.md`."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import yaml


APPROVED_BRIEF_STATUSES = frozenset({"reviewed", "confirmed", "locked"})
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.S)
_TODO_TOKEN_RE = re.compile(r"^_?TODO(?:\s*:[^_|\n]*)?_?$", re.I)


def format_yaml_error(exc: Exception) -> str:
    """Return a sanitized YAML error summary without source line snippets or tags."""
    mark = getattr(exc, "problem_mark", None)
    if mark is not None:
        return (
            f"YAML parse error ({type(exc).__name__} at "
            f"line {mark.line + 1}, column {mark.column + 1})"
        )
    return f"YAML parse error ({type(exc).__name__})"


def _extract_frontmatter_and_body(text: str) -> tuple[dict[str, Any], str, str | None]:
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text, "missing YAML frontmatter"
    raw_yaml = match.group(1)
    body = text[match.end():]
    try:
        loaded = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        return {}, body, f"malformed YAML frontmatter: {format_yaml_error(exc)}"
    if not isinstance(loaded, dict):
        return {}, body, "YAML frontmatter must be a mapping"
    return loaded, body, None


def _strip_html_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->", "", text, flags=re.S)


def _is_hr_line(stripped: str) -> bool:
    return bool(re.fullmatch(r"(?:[-*_]\s*){3,}", stripped))


def _extract_sharpened_rq_lines(body: str) -> list[str]:
    cleaned_body = _strip_html_comments(body)
    section_match = re.search(r"^##\s+1\.(?:\s|\Z).*?(?=^##\s+\d+\.|\Z)", cleaned_body, re.M | re.S)
    if not section_match:
        return []
    section_lines = section_match.group(0).splitlines()
    captured: list[str] = []
    collecting = False
    for line in section_lines:
        stripped = line.strip()
        if not collecting:
            header_match = re.match(
                r"^\*\*Sharpened RQ\*\*\s*(?:\([^)]*\))?\s*:?(.*)$", stripped, re.I
            )
            if header_match:
                inline_val = header_match.group(1).strip()
                if inline_val and not _is_hr_line(inline_val):
                    captured.append(inline_val)
                collecting = True
            continue
        if re.match(r"^#{1,6}\s", stripped) or re.match(
            r"^\*\*[^*]+\*\*\s*(?:\([^)]*(?:\)\s*:|$)|:)", stripped
        ):
            break
        if _is_hr_line(stripped):
            continue
        if stripped:
            captured.append(stripped)
    return captured


def _extract_sharpened_rq(body: str) -> str:
    return " ".join(_extract_sharpened_rq_lines(body)).strip()


def _is_unresolved_line(line: str) -> bool:
    cleaned = line.strip()
    if not cleaned or _is_hr_line(cleaned):
        return True
    unquoted = re.sub(r"^(?:>\s*)+", "", cleaned).strip()
    if not unquoted or _is_hr_line(unquoted):
        return True
    stripped_item = re.sub(r"^(?:[-*+]|\d+[.)])\s+(?:\[[ xX]?\]\s+)?", "", unquoted)
    core = re.sub(r"^[>*_`~\s]+|[>*_`~\s]+$", "", stripped_item).strip()
    if not core or _is_hr_line(core) or not re.search(r"[^\W_]", core, re.UNICODE):
        return True
    unwrapped = re.sub(r"^[\[<_*\s]+|[\]>_*\s]+$", "", core).strip()
    return (
        bool(_TODO_TOKEN_RE.match(core))
        or bool(_TODO_TOKEN_RE.match(unwrapped))
        or bool(re.match(r"^(?:[\[<]+\s*)?TODO(?:\b|:|\s|[\]>]|$)", core, re.I))
    )


def _is_unresolved_marker(value: str) -> bool:
    lines = _strip_html_comments(value).splitlines()
    return not lines or all(_is_unresolved_line(line) for line in lines)


def _count_todo_items(body: str) -> int:
    count = 0
    for line in _strip_html_comments(body).splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("|") and "|" in stripped[1:]:
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            for cell in cells:
                if _TODO_TOKEN_RE.match(cell) or cell.startswith("_TODO"):
                    count += 1
            continue
        candidate = re.sub(r"^(?:[-*+]|\d+[.)])\s+(?:\[[ xX]?\]\s+)?", "", stripped)
        if _TODO_TOKEN_RE.match(candidate) or candidate.startswith("_TODO"):
            count += 1
    return count


def check_design_brief_readiness(
    brief_path: str | Path,
    *,
    dossier_gaps_path: str | Path | None = None,
) -> dict[str, Any]:
    """Inspect `.research/design_brief.md` with pragmatic whole-brief approval semantics.

    Decision #1 contract: whole-brief approval uses an explicit frontmatter status
    (`reviewed` | `confirmed` | `locked`), an explicit empty list
    `placeholder_segments: []`, and a non-TODO §1 Sharpened RQ. Unfilled `_TODO_`
    items in §§2-5 produce advisory warnings rather than blocking draft saves or
    orientation.
    """

    path = Path(brief_path)
    if not path.exists():
        return {
            "exists": False,
            "path": str(path),
            "sha256": None,
            "status": "missing",
            "approved": False,
            "ready_for_downstream": False,
            "placeholder_segments": [],
            "source": "",
            "sharpened_rq": "",
            "blocking_reasons": [f"design brief not found: {path}"],
            "advisory_warnings": [],
        }

    raw_bytes = path.read_bytes()
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8", errors="replace")
    meta, body, fm_error = _extract_frontmatter_and_body(text)

    blocking: list[str] = []
    warnings: list[str] = []
    if fm_error:
        blocking.append(fm_error)

    status = str(meta.get("status") or "draft").strip().lower()
    approved = status in APPROVED_BRIEF_STATUSES

    if "placeholder_segments" not in meta:
        placeholders: list[Any] = []
        blocking.append("placeholder_segments must be explicitly declared as a YAML list (e.g. [])")
    else:
        raw_placeholders = meta.get("placeholder_segments")
        if isinstance(raw_placeholders, list):
            placeholders = list(raw_placeholders)
        else:
            placeholders = [] if raw_placeholders is None else [raw_placeholders]
            blocking.append("placeholder_segments must be a YAML list (e.g. [])")

    if placeholders:
        blocking.append(f"brief still contains placeholder_segments: {placeholders}")

    rq_lines = _extract_sharpened_rq_lines(body)
    sharpened_rq = " ".join(rq_lines).strip()
    if not rq_lines or all(_is_unresolved_line(line) for line in rq_lines) or _is_unresolved_line(sharpened_rq):
        blocking.append("§1 Sharpened RQ is empty or still marked _TODO_")

    if not approved:
        blocking.append(
            f"brief status is {status!r}; whole-brief approval requires reviewed, confirmed, or locked"
        )

    source = str(meta.get("source") or "").strip()
    if source and dossier_gaps_path is not None:
        if "#" in source:
            raw_file, raw_id = source.split("#", 1)
            gap_file = raw_file.strip()
            gap_id = raw_id.strip()
        else:
            gap_file = source
            gap_id = ""
        if not gap_id:
            warnings.append(
                f"upstream gaps file reference {source!r} is missing '#<gap_id>' fragment"
            )
        brief_dir = path.parent.resolve()
        gaps_candidate: Path | None = None
        if gap_file:
            selected_candidate = (brief_dir / gap_file).resolve()
            if not selected_candidate.is_relative_to(brief_dir):
                warnings.append(
                    f"upstream gaps file {gap_file!r} escapes design brief directory"
                )
            elif not selected_candidate.is_file():
                warnings.append(
                    f"upstream gaps file {gap_file!r} referenced by design_brief.md is missing"
                )
            else:
                gaps_candidate = selected_candidate
        else:
            gaps_candidate = Path(dossier_gaps_path)
            if not gaps_candidate.is_file():
                warnings.append(
                    f"upstream gaps file {gaps_candidate.name} referenced by {source!r} is missing"
                )
        if gaps_candidate is not None and gaps_candidate.is_file():
            try:
                dossier = yaml.safe_load(gaps_candidate.read_text(encoding="utf-8"))
                if not isinstance(dossier, dict):
                    warnings.append(
                        f"upstream gaps file {gaps_candidate.name} must be a YAML mapping"
                    )
                else:
                    raw_gaps = dossier.get("gaps")
                    if raw_gaps is not None and not isinstance(raw_gaps, list):
                        warnings.append(
                            f"upstream gaps file {gaps_candidate.name} `gaps` field must be a YAML list"
                        )
                    else:
                        found_gap = False
                        for entry in raw_gaps or []:
                            if isinstance(entry, dict) and str(entry.get("id") or "") == gap_id:
                                found_gap = True
                                stmt = str(entry.get("statement") or "").strip()
                                if stmt and sharpened_rq == stmt and not approved:
                                    warnings.append(
                                        "Sharpened RQ still matches upstream gap statement verbatim; confirm or refine before locking"
                                    )
                                break
                        if gap_id and not found_gap:
                            warnings.append(
                                f"upstream gaps file {gaps_candidate.name} does not contain referenced gap id {gap_id!r}"
                            )
            except yaml.YAMLError as exc:
                warnings.append(
                    f"could not inspect upstream gaps file {gaps_candidate.name}: {format_yaml_error(exc)}"
                )

    todo_count = _count_todo_items(body)
    if todo_count:
        warnings.append(f"brief still contains {todo_count} advisory _TODO_ item(s) across §§1-5")

    return {
        "exists": True,
        "path": str(path),
        "sha256": sha256,
        "status": status,
        "approved": approved,
        "ready_for_downstream": not blocking,
        "placeholder_segments": placeholders,
        "source": source,
        "sharpened_rq": sharpened_rq,
        "blocking_reasons": blocking,
        "advisory_warnings": warnings,
    }
