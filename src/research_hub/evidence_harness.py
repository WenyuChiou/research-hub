"""Evidence-agent role contracts and deterministic packet validation."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker

from research_hub.run_provenance import _safe_short_ref, safe_schema_error_message


@dataclass(frozen=True)
class ResearchAgentProfile:
    role: str
    tools: tuple[str, ...]
    output: str
    may_write: bool = False


ROLE_PROFILES = {
    "discovery_researcher": ResearchAgentProfile(
        "Discovery Researcher", ("web", "files", "scholarly_api"), "prose+source-locators"
    ),
    "evidence_verifier": ResearchAgentProfile(
        "Evidence Verifier", ("files", "scholarly_api"), "identity-and-claim-findings"
    ),
    "contradiction_falsifier": ResearchAgentProfile(
        "Contradiction/Falsifier", ("web", "files", "scholarly_api"), "counterevidence-prose"
    ),
    "reproducibility_reviewer": ResearchAgentProfile(
        "Reproducibility Reviewer", ("files",), "reproducibility-findings"
    ),
    "no_tool_synthesizer": ResearchAgentProfile(
        "No-tool Synthesizer", (), "ResearchEvidencePacket"
    ),
}


def filter_agent_results(results: list[Any]) -> list[dict[str, Any]]:
    """Drop null and explicitly failed parallel results before synthesis."""

    return [
        result
        for result in results
        if isinstance(result, dict) and result and result.get("ok", True) is not False
        and result.get("status") not in ("failed", "error", "cancelled", "canceled", "declined", "timeout", "blocked")
    ]


def validate_evidence_packet(
    packet: dict[str, Any], *, source_audit: dict[str, Any] | None = None,
    artifact_root: Path | None = None,
) -> list[dict[str, str]]:
    """Validate v1; optionally bind a separate audit to saved source artifacts."""
    schema_path = Path(__file__).with_name("schemas") / "research-evidence-packet-1.0.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    findings: list[dict[str, str]] = []
    for error in sorted(
        validator.iter_errors(packet),
        key=lambda item: tuple(str(part) for part in item.path),
    ):
        path = "$" + "".join(
            f"[{part}]" if isinstance(part, int) else f".{part}" for part in error.path
        )
        findings.append({"path": path, "message": safe_schema_error_message(error, path)})
    if not isinstance(packet, dict):
        return findings

    raw_sources = packet.get("sources") if isinstance(packet.get("sources"), list) else []
    sources = [source for source in raw_sources if isinstance(source, dict)]
    source_ids = [source["source_id"] for source in sources if isinstance(source.get("source_id"), str)]
    source_by_id = {source["source_id"]: source for source in sources if isinstance(source.get("source_id"), str)}
    duplicate_source_ids = sorted({source_id for source_id in source_ids if source_ids.count(source_id) > 1})
    if duplicate_source_ids:
        findings.append(
            {
                "path": "$.sources",
                "message": "duplicate source IDs: " + ", ".join(_safe_short_ref(sid, limit=64) for sid in duplicate_source_ids),
            }
        )
    raw_claims = packet.get("claims") if isinstance(packet.get("claims"), list) else []
    claims = [claim for claim in raw_claims if isinstance(claim, dict)]
    claim_ids = [claim["claim_id"] for claim in claims if isinstance(claim.get("claim_id"), str)]
    duplicate_claim_ids = sorted({claim_id for claim_id in claim_ids if claim_ids.count(claim_id) > 1})
    if duplicate_claim_ids:
        findings.append(
            {
                "path": "$.claims",
                "message": "duplicate claim IDs: " + ", ".join(_safe_short_ref(cid, limit=64) for cid in duplicate_claim_ids),
            }
        )
    for index, claim in enumerate(raw_claims):
        if not isinstance(claim, dict):
            continue
        raw_supp = (
            [sid for sid in claim["supporting_source_ids"] if isinstance(sid, str)]
            if isinstance(claim.get("supporting_source_ids"), list)
            else []
        )
        raw_opp = (
            [sid for sid in claim["opposing_source_ids"] if isinstance(sid, str)]
            if isinstance(claim.get("opposing_source_ids"), list)
            else []
        )
        linked = set(raw_supp) | set(raw_opp)
        unknown = sorted(linked - set(source_ids))
        if unknown:
            findings.append(
                {
                    "path": f"$.claims[{index}]",
                    "message": "claim references unknown sources: " + ", ".join(_safe_short_ref(sid, limit=64) for sid in unknown),
                }
            )
        if claim.get("verification_status") == "supported" and not raw_supp:
            findings.append(
                {
                    "path": f"$.claims[{index}].verification_status",
                    "message": "supported claims require at least one supporting source",
                }
            )
        if claim.get("verification_status") == "supported":
            raw_records = claim.get("verification_records") if isinstance(claim.get("verification_records"), list) else []
            records = {
                record["source_id"]: record.get("status")
                for record in raw_records
                if isinstance(record, dict) and isinstance(record.get("source_id"), str)
            }
            for source_id in raw_supp:
                source = source_by_id.get(source_id, {})
                safe_sid = _safe_short_ref(source_id, limit=64)
                if source.get("identity_status") != "verified":
                    findings.append(
                        {
                            "path": f"$.claims[{index}].supporting_source_ids",
                            "message": f"supported claim relies on non-verified source: {safe_sid}",
                        }
                    )
                if records.get(source_id) != "supports":
                    findings.append(
                        {
                            "path": f"$.claims[{index}].verification_records",
                            "message": f"evidence verifier did not confirm claim support: {safe_sid}",
                        }
                    )
    if source_audit is not None and not findings:
        from research_hub.source_audit import validate_source_audit
        findings.extend(validate_source_audit(packet, source_audit, artifact_root=artifact_root))
    return findings


def synthesize_evidence_packet(
    *,
    query: str,
    researcher_results: list[Any],
    sources: list[dict[str, Any]],
    claims: list[dict[str, Any]],
    contradictions: list[str] | None = None,
    gaps: list[str] | None = None,
    confidence: str = "low",
    warnings: list[str] | None = None,
    human_decisions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Structure evidence references, retaining coverage limits, then validate.

    The returned ok flag describes packet validation, not research completion.
    """

    successful = [
        (index, result) for index, result in enumerate(researcher_results)
        if filter_agent_results([result])
    ]
    coverage_warnings = list(warnings or [])
    for index, result in enumerate(researcher_results):
        if not filter_agent_results([result]):
            limit = "unavailable or failed"
        elif result.get("status") == "partial":
            limit = "partial"
        elif result.get("status") == "completed" or (
            result.get("status") is None and result.get("ok") is True
        ):
            continue
        else:
            limit = "completion unknown"
        coverage_warnings.append(
            f"Researcher result {index}: {limit}; coverage remains unresolved."
        )
    packet = {
        "schema_version": "1.0",
        "query": query,
        "sources": sources,
        "claims": claims,
        "contradictions": contradictions or [],
        "gaps": gaps or [],
        "confidence": confidence,
        "provenance": {
            "researcher_outputs": [
                str(result.get("evidence_ref") or result.get("source") or f"result:{index}")
                for index, result in successful
            ],
            "synthesizer": "no-tool",
            "validated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        },
        "warnings": coverage_warnings,
        "human_decisions": human_decisions or [],
    }
    findings = validate_evidence_packet(packet)
    return {"ok": not findings, "packet": packet, "findings": findings}
