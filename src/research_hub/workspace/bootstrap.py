"""One-shot topic bootstrap: retrieve unverified candidate open metadata/abstracts into a workspace project."""

from __future__ import annotations

import uuid
from typing import Any

from research_hub.locks import file_lock

from .core import Workspace, WorkspaceError, encoded, now, safe_path


_MAX_QUERY_CHARS = 500
_MIN_LIMIT = 1
_MAX_LIMIT = 15


def _normalize_doi(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()
    return cleaned


def _normalize_title(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    return " ".join(raw.lower().split())


def _derive_category(venue: str, fallback: str) -> str:
    cleaned = (venue or "").strip()
    if cleaned:
        short = cleaned.split("(")[0].split(" - ")[0].strip()
        if short and len(short) <= 36:
            return short
        if short:
            return short[:33].rstrip() + "..."
    fallback_clean = " ".join(fallback.split())
    return fallback_clean[:36] if fallback_clean else "Topic Bootstrap"


def _search_backend(backend_name: str, query: str, limit: int) -> list[Any]:
    if backend_name == "openalex":
        from research_hub.search.openalex import OpenAlexBackend

        return list(OpenAlexBackend(delay_seconds=0.05, timeout=15).search(query, limit=limit) or [])
    if backend_name == "crossref":
        from research_hub.search.crossref import CrossrefBackend

        return list(CrossrefBackend(timeout=15).search(query, limit=limit) or [])
    raise WorkspaceError(f"Unsupported bootstrap provider: {backend_name}", "invalid_request")


def bootstrap_project_topic(
    workspace: Workspace,
    project_id: str,
    *,
    query: str,
    limit: int = 8,
    providers: tuple[str, ...] = ("openalex", "crossref"),
) -> dict[str, Any]:
    """Retrieve initial candidate literature for *query*, deduplicate, ingest as unverified records, and assign starter categories."""
    workspace.project(project_id)
    if not isinstance(query, str) or not query.strip() or len(query.strip()) > _MAX_QUERY_CHARS:
        raise WorkspaceError("Bootstrap topic query must be 1 to 500 characters", "invalid_request")
    if type(limit) is not int or not (_MIN_LIMIT <= limit <= _MAX_LIMIT):
        raise WorkspaceError(
            f"Bootstrap limit must be an integer between {_MIN_LIMIT} and {_MAX_LIMIT}",
            "invalid_request",
        )

    cleaned_query = " ".join(query.strip().split())
    warnings: list[str] = []
    papers: list[Any] = []
    provider_used = ""

    for provider in providers:
        try:
            candidate_papers = [p for p in _search_backend(provider, cleaned_query, limit) if p and getattr(p, "title", "")]
        except Exception as exc:
            warnings.append(f"{provider} search failed: {type(exc).__name__}")
            continue
        if candidate_papers:
            papers = candidate_papers[:limit]
            provider_used = provider
            break
        warnings.append(f"{provider} returned 0 matching records.")

    lock_target = safe_path(workspace.root, f".research/projects/{project_id}/bootstrap")
    lock_target.parent.mkdir(parents=True, exist_ok=True)
    added_sources: list[dict[str, Any]] = []
    skipped_duplicates = 0

    with file_lock(lock_target):
        existing_sources = [r for r in workspace.records(project_id) if r.get("kind") == "source"]
        seen_dois = {
            norm
            for r in existing_sources
            if (norm := _normalize_doi((r.get("data") or {}).get("doi")))
        }
        seen_titles = {
            norm
            for r in existing_sources
            if (norm := _normalize_title((r.get("data") or {}).get("title")))
        }

        curations: list[dict[str, Any]] = []
        for idx, paper in enumerate(papers):
            title = " ".join(str(getattr(paper, "title", "") or "").split())
            if not title:
                continue
            doi = _normalize_doi(getattr(paper, "doi", ""))
            norm_title = _normalize_title(title)
            if (doi and doi in seen_dois) or (norm_title in seen_titles):
                skipped_duplicates += 1
                continue

            raw_url = str(getattr(paper, "url", "") or getattr(paper, "pdf_url", "") or "").strip()
            locator = f"https://doi.org/{doi}" if doi else (raw_url or f"urn:bootstrap:{project_id}:{idx}")
            raw_year = getattr(paper, "year", None)
            year_str = str(raw_year) if isinstance(raw_year, int) and 1000 <= raw_year <= 9999 else ""
            venue = str(getattr(paper, "venue", "") or "").strip()
            raw_authors = getattr(paper, "authors", None) or []
            authors = [a.strip() for a in raw_authors[:25] if isinstance(a, str) and a.strip()]
            abstract = " ".join(str(getattr(paper, "abstract", "") or "").split())
            if not abstract:
                reading_scope = "metadata"
                summary = f"{venue or 'Indexed scholarly work'} ({year_str or 'n.d.'})."
            elif len(abstract) <= 8000:
                reading_scope = "abstract"
                summary = abstract
            else:
                reading_scope = "abstract-snippet"
                summary = abstract[:7997] + "..."
            source_payload: dict[str, Any] = {
                "title": title,
                "locator": locator,
                "tags": ["topic-bootstrap", provider_used or "search"],
                "reading_scope": reading_scope,
                "summary": summary,
            }
            if doi:
                source_payload["doi"] = doi
            if year_str:
                source_payload["year"] = year_str
            if venue:
                source_payload["venue"] = venue
            if authors:
                source_payload["authors"] = authors

            saved = workspace.add_record(project_id, kind="source", data=source_payload)
            added_sources.append(saved)
            curations.append(
                {
                    "source_id": saved["id"],
                    "category": _derive_category(venue, cleaned_query),
                }
            )
            if doi:
                seen_dois.add(doi)
            seen_titles.add(norm_title)

        if curations:
            workspace.add_records_batch(project_id, kind="source_curation", items=curations)

        audit_record = {
            "query": cleaned_query,
            "provider": provider_used or ",".join(providers),
            "limit": limit,
            "retrieved_at": now(),
            "status": "completed" if added_sources or skipped_duplicates else "degraded",
            "added_count": len(added_sources),
            "skipped_duplicates": skipped_duplicates,
            "warnings": warnings,
        }
        with workspace.db(write=True) as db:
            db.execute(
                "INSERT INTO records VALUES (?,?,?,?)",
                (uuid.uuid4().hex, project_id, "search", encoded(audit_record)),
            )
        revision = workspace.project_revision(project_id)

    ok = bool(added_sources or skipped_duplicates or not warnings)
    response: dict[str, Any] = {
        "ok": ok,
        "project_id": project_id,
        "query": cleaned_query,
        "provider": provider_used or None,
        "added_count": len(added_sources),
        "skipped_duplicates": skipped_duplicates,
        "sources": added_sources,
        "revision": revision,
        "warnings": warnings,
        "untrusted_content_hint": True,
    }
    if not ok:
        response["error"] = "No bootstrap papers retrieved; external search provider unavailable."
        response["code"] = "provider_unavailable"
    return response
