"""v0.67 Track B: `research-hub context` CLI subcommand group.

Phase 2 of the Codex skills brief. Lets users / scripts invoke the
workspace-skill's logic from shell instead of through an AI session.

Three subcommands:
- `context init`     - bootstrap an empty .research/ skeleton (idempotent)
- `context audit`    - check .research/ files for required fields, freshness, and dataset paths
- `context compress` - print a pointer to the research-context-compressor skill
                       (or --print-prompt to emit the canonical prompt)

CLI is intentionally thin. Real semantic compression is an AI task
performed by the `research-context-compressor` skill, not by this module.
"""

from __future__ import annotations

import glob as _glob
import json
import re
from datetime import datetime, timezone
from pathlib import Path

# These are the v1 schema files declared in docs/research-workspace-manifest.md
SKELETON_FILES: tuple[tuple[str, str], ...] = (
    (
        "project_manifest.yml",
        (
            "# research-workspace manifest v1 — see docs/research-workspace-manifest.md\n"
            'project_name: ""\n'
            'research_area: ""\n'
            'research_question: ""\n'
            'current_stage: ""           # discovery | exploration | experiments | writing | rebuttal | submission\n'
            "primary_tools: []\n"
            "key_repositories: []\n"
            "data_sources: []\n"
            "model_components: []\n"
            "main_entrypoints: []\n"
            "important_outputs: []\n"
            'paper_or_deliverable: ""\n'
            f'last_updated: "{datetime.now(timezone.utc).date().isoformat()}"\n'
        ),
    ),
    (
        "experiment_matrix.yml",
        (
            "# experiment_matrix.yml v1\n"
            "experiments: []\n"
            "# Example entry:\n"
            '#   - id: "E1"\n'
            '#     hypothesis: "..."\n'
            '#     status: planned   # planned | running | complete | abandoned\n'
        ),
    ),
    (
        "data_dictionary.yml",
        (
            "# data_dictionary.yml v1\n"
            "datasets: []\n"
            "# Example entry:\n"
            '#   - id: "harvey-2017"\n'
            '#     description: "Hurricane Harvey flood depth grids"\n'
            '#     source: "FEMA"\n'
            '#     format: "GeoTIFF"\n'
            '#     location: "data/harvey/"\n'
        ),
    ),
    ("decisions.md", "# Decisions log (ADR-style)\n\n"),
    ("open_questions.md", "# Open questions\n\n"),
    ("run_log.md", "# Run log (append-only)\n\n"),
)


CANONICAL_COMPRESSION_PROMPT = """\
Compress this project context for future agents.

Read .research/project_manifest.yml first if it exists, then inspect:
- README.md
- .research/design_brief.md (if it exists: read frontmatter `status`, `source`,
  `placeholder_segments`, §1 Sharpened RQ and explicit nonclaims; record
  `provenance.from_gap`, `provenance.brief_status`, and `provenance.brief_sha256`
  in project_manifest.yml when design_brief.md exists)
- pyproject.toml / package.json / requirements.txt
- docs/, scripts/, notebooks/, notes/, drafts/, sources/
- data/ and outputs/ directory listings (don't read every file)
- git log --oneline -20

Then write or refresh the .research/ files:
- project_manifest.yml  (REQUIRED: project_name, research_area,
  research_question, current_stage, last_updated)
- experiment_matrix.yml (if scripts/ or notebooks/ exist)
- data_dictionary.yml   (if data/ exists)

Append a single-paragraph entry to .research/run_log.md describing what
you did. Update existing files in place; do NOT overwrite human-edited
fields. If design_brief.md has non-empty placeholder_segments, note that
it is not yet advisor-ready. If a required field is unknown, leave it empty
and add an entry to .research/open_questions.md.

Print a 5-line summary at the end: which files were written, how many
experiments and datasets you found, brief provenance/readiness status, and
any questions surfaced.
"""


def _project_root_from_args(args, cfg) -> Path:
    """Resolve the .research/ parent directory.

    Default: cfg.research_hub_dir.parent (i.e. the vault root). Override with
    --vault arg if provided. Raises ValueError if neither resolves.
    """
    explicit = getattr(args, "vault", None)
    if explicit:
        return Path(explicit).resolve()
    if cfg is not None and getattr(cfg, "research_hub_dir", None):
        return Path(cfg.research_hub_dir).parent.resolve()
    raise ValueError("--vault is required when no research-hub config is loaded")


def context_init(args, cfg) -> int:
    """Create a `.research/` skeleton at the resolved project root.

    Idempotent: never overwrites an existing file. Skips files that
    already exist and reports them as 'kept'.
    """
    root = _project_root_from_args(args, cfg)
    research_dir = root / ".research"
    research_dir.mkdir(parents=True, exist_ok=True)

    written: list[str] = []
    kept: list[str] = []
    for name, body in SKELETON_FILES:
        path = research_dir / name
        if path.exists():
            kept.append(name)
            continue
        path.write_text(body, encoding="utf-8")
        written.append(name)

    print(f"[context init] root: {root}")
    print(f"  Wrote {len(written)} new file(s):")
    for name in written:
        print(f"    + .research/{name}")
    if kept:
        print(f"  Kept {len(kept)} existing file(s) untouched:")
        for name in kept:
            print(f"    = .research/{name}")
    print()
    print("  Next: edit .research/project_manifest.yml to fill in real values,")
    print("  or load the `research-context-compressor` skill in an AI session")
    print("  and ask it to populate them automatically.")
    return 0


_REMOTE_URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")


def _load_yaml_checked(path: Path) -> tuple[dict | None, str | None]:
    if not path.exists():
        return None, None
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore[import-not-found]
        loaded = yaml.safe_load(text)
    except Exception as exc:
        from research_hub.design_brief import format_yaml_error

        return None, format_yaml_error(exc)
    if loaded is None:
        return {}, None
    if not isinstance(loaded, dict):
        return None, "top-level YAML value must be a mapping"
    return loaded, None


def _load_yaml_safe(path: Path) -> dict:
    loaded, _err = _load_yaml_checked(path)
    return loaded if loaded is not None else {}


def context_audit(args, cfg) -> int:
    """Audit `.research/` for schema correctness, freshness, and upstream staleness.

    Prints `[OK]` / `[WARN]` lines, exits 0 unless any FAIL appears
    (audit currently does not produce FAILs — only OK / WARN / INFO).
    """
    from research_hub.design_brief import check_design_brief_readiness

    root = _project_root_from_args(args, cfg)
    research_dir = root / ".research"

    if not research_dir.exists():
        print(f"[context audit] root: {root}")
        print("  [WARN] .research/ does not exist — run `research-hub context init` first")
        return 0

    print(f"[context audit] root: {root}")
    issues = 0
    manifest: dict | None = None
    manifest_path = research_dir / "project_manifest.yml"
    if not manifest_path.exists():
        print("  [WARN] project_manifest.yml is missing")
        issues += 1
    else:
        manifest, manifest_err = _load_yaml_checked(manifest_path)
        if manifest_err or manifest is None:
            print(f"  [WARN] project_manifest.yml invalid: {manifest_err}")
            issues += 1
        else:
            required = ("project_name", "research_area", "research_question",
                        "current_stage", "last_updated")
            missing = [f for f in required if not str(manifest.get(f, "") or "").strip()]
            if missing:
                print(f"  [WARN] project_manifest.yml missing required fields: {missing}")
                issues += 1
            else:
                print("  [OK]   project_manifest.yml has all required fields")
            last_updated = str(manifest.get("last_updated", "") or "").strip()
            if last_updated:
                try:
                    dt = datetime.fromisoformat(last_updated.replace("Z", "+00:00"))
                    now_dt = (
                        datetime.now(timezone.utc)
                        if dt.tzinfo is not None
                        else datetime.now()
                    )
                    base_dt = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt
                    age_days = (now_dt - base_dt).days
                    if age_days > 90:
                        print(f"  [WARN] project_manifest.yml last_updated is {age_days} days old (>90)")
                        issues += 1
                    else:
                        print(f"  [OK]   last_updated {age_days} days ago")
                except ValueError:
                    print(f"  [WARN] last_updated {last_updated!r} is not ISO date format")
                    issues += 1

    brief_path = research_dir / "design_brief.md"
    provenance = manifest.get("provenance") if isinstance(manifest, dict) else None
    recorded_brief_sha = (
        str(provenance.get("brief_sha256") or "").strip()
        if isinstance(provenance, dict)
        else ""
    )
    recorded_brief_status = (
        str(provenance.get("brief_status") or "").strip()
        if isinstance(provenance, dict)
        else ""
    )
    recorded_from_gap = (
        str(provenance.get("from_gap") or "").strip()
        if isinstance(provenance, dict)
        else ""
    )
    gaps_warnings_emitted: set[str] = set()
    if brief_path.exists():
        brief = check_design_brief_readiness(
            brief_path, dossier_gaps_path=research_dir / "topic_dossier.gaps.yml"
        )
        if brief["placeholder_segments"]:
            print(
                "  [WARN] design_brief.md contains placeholder_segments: "
                f"{brief['placeholder_segments']}"
            )
            issues += 1
        for reason in brief["blocking_reasons"]:
            if brief["placeholder_segments"] and reason.startswith(
                "brief still contains placeholder_segments:"
            ):
                continue
            print(f"  [WARN] design_brief.md not ready: {reason}")
            issues += 1
        if recorded_from_gap and recorded_from_gap != brief["source"]:
            print(
                "  [WARN] project_manifest.yml provenance.from_gap "
                f"({recorded_from_gap!r}) disagrees with design_brief.md "
                f"source ({brief['source']!r})"
            )
            issues += 1
        if (
            recorded_brief_status
            and recorded_brief_status.lower() != str(brief["status"]).lower()
        ):
            print(
                "  [WARN] project_manifest.yml provenance.brief_status "
                f"({recorded_brief_status!r}) disagrees with design_brief.md "
                f"status ({brief['status']!r})"
            )
            issues += 1
        for warning in brief["advisory_warnings"]:
            if warning.startswith(("upstream gaps file", "could not inspect upstream gaps file")):
                print(f"  [WARN] {warning}")
                gaps_warnings_emitted.add(warning)
                issues += 1
        if recorded_brief_sha and brief["sha256"] and recorded_brief_sha != brief["sha256"]:
            print(
                "  [WARN] project_manifest.yml provenance.brief_sha256 is stale "
                "relative to design_brief.md"
            )
            issues += 1
        elif (
            not recorded_brief_sha
            and manifest_path.exists()
            and brief_path.stat().st_mtime > manifest_path.stat().st_mtime
        ):
            print(
                "  [WARN] design_brief.md is newer than project_manifest.yml "
                "(refresh manifest provenance)"
            )
            issues += 1
    elif recorded_brief_sha or recorded_brief_status or recorded_from_gap:
        print(
            "  [WARN] project_manifest.yml records design_brief provenance, "
            "but design_brief.md is missing"
        )
        issues += 1

    gaps_path = research_dir / "topic_dossier.gaps.yml"
    if gaps_path.exists():
        gaps_doc, gaps_err = _load_yaml_checked(gaps_path)
        gaps_msg: str | None = None
        if gaps_err or gaps_doc is None:
            gaps_msg = f"topic_dossier.gaps.yml invalid: {gaps_err}"
        elif "gaps" in gaps_doc and gaps_doc.get("gaps") is not None and not isinstance(gaps_doc.get("gaps"), list):
            gaps_msg = "upstream gaps file topic_dossier.gaps.yml `gaps` field must be a YAML list"
        if gaps_msg and gaps_msg not in gaps_warnings_emitted and (
            not gaps_warnings_emitted
        ):
            print(f"  [WARN] {gaps_msg}")
            issues += 1

    sqlite_path = research_dir / "workspace.sqlite3"
    if sqlite_path.exists():
        sqlite_mtime = sqlite_path.stat().st_mtime
        if manifest_path.exists() and sqlite_mtime > manifest_path.stat().st_mtime + 1.0:
            print(
                "  [WARN] workspace.sqlite3 is newer than project_manifest.yml "
                "(curation/screening may have changed)"
            )
            issues += 1

    em_path = research_dir / "experiment_matrix.yml"
    if em_path.exists():
        em, em_err = _load_yaml_checked(em_path)
        if em_err or em is None:
            print(f"  [WARN] experiment_matrix.yml invalid: {em_err}")
            issues += 1
        else:
            raw_experiments = em.get("experiments")
            if raw_experiments is None:
                experiments: list = []
            elif not isinstance(raw_experiments, list):
                print("  [WARN] experiment_matrix.yml `experiments` must be a list")
                experiments = []
                issues += 1
            else:
                experiments = raw_experiments
            ids = [str(e.get("id", "")).strip() for e in experiments if isinstance(e, dict)]
            dup_ids = [i for i in ids if i and ids.count(i) > 1]
            if dup_ids:
                print(f"  [WARN] experiment_matrix.yml has duplicate IDs: {sorted(set(dup_ids))}")
                issues += 1
            elif raw_experiments is None or isinstance(raw_experiments, list):
                print(f"  [OK]   experiment_matrix.yml: {len(experiments)} experiment(s), unique IDs")

    dd_path = research_dir / "data_dictionary.yml"
    if dd_path.exists():
        dd, dd_err = _load_yaml_checked(dd_path)
        if dd_err or dd is None:
            print(f"  [WARN] data_dictionary.yml invalid: {dd_err}")
            issues += 1
        else:
            datasets = dd.get("datasets") or []
            if not isinstance(datasets, list):
                print("  [WARN] data_dictionary.yml `datasets` must be a list")
                issues += 1
                datasets = []
            missing_paths: list[str] = []
            local_checked = 0
            remote_skipped = 0
            for ds in datasets:
                if not isinstance(ds, dict):
                    continue
                ds_id = str(ds.get("name") or ds.get("id") or "?").strip()
                loc = str(ds.get("path") or ds.get("location") or "").strip()
                if not loc:
                    continue
                if _REMOTE_URL_RE.match(loc):
                    remote_skipped += 1
                    continue
                local_checked += 1
                if any(ch in loc for ch in "*?["):
                    glob_pattern = loc if Path(loc).is_absolute() else str(root / loc)
                    if not _glob.glob(glob_pattern, recursive=True):
                        missing_paths.append(f"{ds_id} -> {loc} (0 glob matches)")
                elif not Path(loc).is_absolute() and not (root / loc).exists():
                    missing_paths.append(f"{ds_id} -> {loc}")
                elif Path(loc).is_absolute() and not Path(loc).exists():
                    missing_paths.append(f"{ds_id} -> {loc}")
            if missing_paths:
                print(f"  [WARN] data_dictionary.yml: {len(missing_paths)} dataset path(s) not found:")
                for entry in missing_paths[:5]:
                    print(f"           {entry}")
                issues += 1
            elif local_checked == 0 and datasets:
                print(
                    f"  [OK]   data_dictionary.yml: {len(datasets)} dataset(s) "
                    f"({remote_skipped} remote URL(s), no local paths to verify)"
                )
            else:
                print(f"  [OK]   data_dictionary.yml: {len(datasets)} dataset(s); all paths exist")

    if issues == 0:
        print("\n[context audit] all checks passed")
    else:
        print(f"\n[context audit] {issues} warning(s); review above")
    return 0  # WARNs are non-fatal


def context_compress(args, cfg) -> int:
    """Point the user at the research-context-compressor AI skill.

    With --print-prompt, emit the canonical compression prompt for piping
    into Claude / Codex / Gemini sessions.
    """
    if getattr(args, "print_prompt", False):
        print(CANONICAL_COMPRESSION_PROMPT)
        return 0

    root = _project_root_from_args(args, cfg)
    print(f"[context compress] root: {root}")
    print()
    print("  Compression is performed by the `research-context-compressor` AI skill.")
    print("  This CLI does not run the LLM directly. Two options:")
    print()
    print("  1. Open an AI session (Claude / Cursor / Codex / Gemini), make sure")
    print("     the `research-context-compressor` skill is loaded, then say:")
    print("       \"Compress this project context for future agents.\"")
    print()
    print("  2. Pipe the canonical prompt into a CLI assistant directly:")
    print("       research-hub context compress --print-prompt | codex exec --full-auto")
    print()
    print("  After compression runs, verify the result with:")
    print("       research-hub context audit")
    return 0


def dispatch(args, cfg) -> int:
    """Single entry point used by cli.py main()."""
    sub = getattr(args, "context_command", None)
    if sub == "init":
        return context_init(args, cfg)
    if sub == "audit":
        return context_audit(args, cfg)
    if sub == "compress":
        return context_compress(args, cfg)
    print(f"unknown context subcommand: {sub!r}", flush=True)
    return 2
