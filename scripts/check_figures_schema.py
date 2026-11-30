#!/usr/bin/env python3
"""Validate `.paper/figures.yml` (and standalone tables) provenance & claim reciprocity."""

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

from research_hub.paper_memory import _load_json_schema, validate_figures_file  # noqa: E402


SCHEMA_PATH = (
    REPO_ROOT
    / "skills"
    / "paper-memory-builder"
    / "references"
    / "figures.schema.json"
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_figures_schema.py",
        usage="%(prog)s [--evidence-root PATH] [--claims-file PATH] [--strict] <path-to-figures.yml> [<more-paths>...]",
        description="Validate .paper/figures.yml provenance and optional reciprocity with claims.yml.",
    )
    parser.add_argument(
        "--evidence-root",
        type=Path,
        default=None,
        help="Optional root directory to verify non-embedded files, source_data, generating_script, and SHA-256 hashes.",
    )
    parser.add_argument(
        "--claims-file",
        type=Path,
        default=None,
        help="Optional .paper/claims.yml path to verify mutual figure/claim references.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Require provenance (source_data/generating_script or embedded document hash+locator) for displays backing supported claims.",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Path(s) to figures.yml files to validate.",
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
            "usage: python scripts/check_figures_schema.py "
            "[--evidence-root PATH] [--claims-file PATH] [--strict] <path-to-figures.yml> [<more-paths>...]",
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

    validator = Draft202012Validator(_load_json_schema("figures.schema.json"))
    all_errors: list[str] = []
    for arg in parsed.paths:
        all_errors.extend(
            validate_figures_file(
                Path(arg),
                validator,
                evidence_root=evidence_root,
                claims_file=parsed.claims_file,
                strict=bool(parsed.strict),
            )
        )

    if all_errors:
        print(
            f"figures schema check FAILED ({len(all_errors)} "
            f"error{'s' if len(all_errors) != 1 else ''}):",
            file=sys.stderr,
        )
        for err in all_errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    n_files = len(parsed.paths)
    print(f"figures schema check OK ({n_files} file{'s' if n_files != 1 else ''})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
