#!/usr/bin/env python3
"""Validate `.paper/claims.yml` files against the anti-leakage & typed-evidence schema.

Usage:

    python scripts/check_claims_schema.py [--evidence-root PATH] [--figures-file PATH] [--strict] <path-to-claims.yml> [<more-paths>...]

Enforces the anti-leakage rule from ``skills/paper-memory-builder/SKILL.md``:

    An active claim with empty or absent ``evidence_artifacts`` (and no valid
    ``manuscript_anchors``) MUST have ``status: gap`` plus a non-empty
    ``gap_reason``. Editorially removed claims use ``status: rejected`` and
    may omit evidence without ``gap_reason``; rejection is editorial removal,
    not scientific contradiction.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from jsonschema import Draft202012Validator  # noqa: E402

from research_hub.paper_memory import (  # noqa: E402
    _load_json_schema,
    check_evidence_artifacts,
    format_schema_path,
    validate_claims_file,
)


SCHEMA_PATH = (
    REPO_ROOT
    / "skills"
    / "paper-memory-builder"
    / "references"
    / "claims.schema.json"
)


def _load_schema() -> dict:
    return _load_json_schema("claims.schema.json")


def _format_path(absolute_path) -> str:
    return format_schema_path(absolute_path)


def _check_evidence_artifacts(path: Path, data: object, evidence_root: Path) -> list[str]:
    return check_evidence_artifacts(path, data, evidence_root, strict=False)


def validate_file(
    path: Path,
    validator: Draft202012Validator,
    evidence_root: Path | None = None,
    *,
    figures_file: Path | None = None,
    strict: bool = False,
) -> list[str]:
    return validate_claims_file(
        path,
        validator,
        evidence_root=evidence_root,
        figures_file=figures_file,
        strict=strict,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_claims_schema.py",
        usage="%(prog)s [--evidence-root PATH] [--figures-file PATH] [--strict] <path-to-claims.yml> [<more-paths>...]",
        description="Validate .paper/claims.yml files against the anti-leakage schema.",
    )
    parser.add_argument(
        "--evidence-root",
        type=Path,
        default=None,
        help="Optional root directory; when set, verify non-empty evidence_artifacts on non-rejected claims resolve safely inside PATH and exist on disk as files.",
    )
    parser.add_argument(
        "--figures-file",
        type=Path,
        default=None,
        help="Optional .paper/figures.yml path to check two-way reciprocity with claims[].figure_or_table.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Require verifiable evidence_artifacts or typed manuscript_anchors on every supported claim.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Path(s) to claims.yml files to validate.",
    )
    return parser


def main(argv: Iterable[str]) -> int:
    raw_args = list(argv)
    if not SCHEMA_PATH.exists():
        print(f"error: schema not found at {SCHEMA_PATH}", file=sys.stderr)
        return 2

    parser = _build_parser()
    try:
        parsed = parser.parse_args(raw_args)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 2

    if not parsed.paths:
        print(
            "usage: python scripts/check_claims_schema.py "
            "[--evidence-root PATH] [--figures-file PATH] [--strict] <path-to-claims.yml> [<more-paths>...]",
            file=sys.stderr,
        )
        return 2

    evidence_root: Path | None = parsed.evidence_root
    if evidence_root is not None and (not evidence_root.exists() or not evidence_root.is_dir()):
        print(
            f"error: --evidence-root is not an existing directory: {evidence_root}",
            file=sys.stderr,
        )
        return 2

    schema = _load_schema()
    validator = Draft202012Validator(schema)

    all_errors: list[str] = []
    for arg in parsed.paths:
        all_errors.extend(
            validate_file(
                Path(arg),
                validator,
                evidence_root=evidence_root,
                figures_file=parsed.figures_file,
                strict=bool(parsed.strict),
            )
        )

    if all_errors:
        print(
            f"claims schema check FAILED ({len(all_errors)} "
            f"error{'s' if len(all_errors) != 1 else ''}):",
            file=sys.stderr,
        )
        for err in all_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    n_files = len(parsed.paths)
    print(f"claims schema check OK ({n_files} file{'s' if n_files != 1 else ''})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
