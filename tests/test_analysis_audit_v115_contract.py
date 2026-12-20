"""Contract tests for research-hub v1.15.0 additive analysis_audit fields & FIGURES hash checks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path

import jsonschema
import pytest

from research_hub.analysis_verifier import verify_analysis

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_A = ROOT / "skills" / "research-analysis-verifier" / "references" / "analysis-audit.schema.json"
SCHEMA_B = ROOT / "src" / "research_hub" / "skills_data" / "research-analysis-verifier" / "references" / "analysis-audit.schema.json"
FIG_SCHEMA_A = ROOT / "skills" / "paper-memory-builder" / "references" / "figures.schema.json"
FIG_SCHEMA_B = ROOT / "src" / "research_hub" / "skills_data" / "paper-memory-builder" / "references" / "figures.schema.json"
UNSAFE_VECTORS = json.loads((ROOT / "tests" / "fixtures" / "unsafe_paths_vectors.json").read_text(encoding="utf-8"))["unsafe_paths"]

_RESERVED_NAMES = {"con", "prn", "aux", "nul"} | {f"{p}{i}" for p in ("com", "lpt") for i in range(1, 10)}


def _sha256_size(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    n = 0
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
            n += len(chunk)
    return h.hexdigest(), n


def _is_safe_rel(rel: str) -> bool:
    if not isinstance(rel, str) or not rel or "\\" in rel or "\x00" in rel or "\n" in rel or "\r" in rel:
        return False
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return False
    for part in rel.split("/"):
        if part in {"", ".", ".."} or part.endswith(".") or ":" in part:
            return False
        if part.split(".", 1)[0].lower() in _RESERVED_NAMES:
            return False
    return True


def _reference_validate_audit(report: dict, project_root: Path, audit_file: Path | None = None) -> list[str]:
    """~40-line pure-stdlib reference validator mirroring the AWS v2.5.0 consumer contract."""
    errs: list[str] = []
    if report.get("schema_version") != "analysis_verifier.v1":
        return ["ANALYSIS002: bad schema_version"]
    for req in ("inputs_manifest", "inputs_digest", "discovery", "project_scopes"):
        if req not in report:
            return [f"ANALYSIS002: missing {req}"]
    manifest = report["inputs_manifest"]
    canonical = [{"path": x["path"], "sha256": x["sha256"], "size": x["size"]} for x in manifest]
    expected_digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    if expected_digest != report["inputs_digest"]:
        errs.append("ANALYSIS005: inputs_digest mismatch")
    root_resolved = project_root.resolve()
    recorded: set[str] = set()
    for item in manifest:
        rel = item["path"]
        if not _is_safe_rel(rel):
            errs.append(f"ANALYSIS005: unsafe path {rel!r}")
            continue
        recorded.add(rel)
        target = root_resolved / Path(*rel.split("/"))
        cur = root_resolved
        linked = False
        for part in rel.split("/"):
            cur = cur / part
            try:
                st = cur.lstat()
            except FileNotFoundError:
                linked = False
                break
            if stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & 0x400):
                linked = True
                break
        if linked or not target.is_file() or not target.resolve().is_relative_to(root_resolved):
            errs.append(f"ANALYSIS005: missing/linked/escaped {rel}")
            continue
        sha, size = _sha256_size(target)
        if size != item["size"] or sha != item["sha256"]:
            errs.append(f"ANALYSIS005: stale {rel}")
    audit_resolved = audit_file.resolve() if audit_file else (root_resolved / ".research" / "analysis_audit.json").resolve()
    for rule in report["discovery"]:
        base_rel = rule["root"]
        if base_rel != "." and not _is_safe_rel(base_rel):
            errs.append(f"ANALYSIS006: unsafe discovery root {base_rel!r}")
            continue
        base_dir = root_resolved if base_rel == "." else (root_resolved / Path(*base_rel.split("/")))
        if not base_dir.is_dir():
            continue
        for match in sorted(base_dir.glob(rule["pattern"])):
            if not match.is_file():
                continue
            if match.resolve() == audit_resolved:
                continue
            rel = match.relative_to(root_resolved).as_posix()
            if rel not in recorded:
                errs.append(f"ANALYSIS006: unrecorded file {rel}")
    return errs


def _make_project(tmp_path: Path, project_id: str = "hydro-abm") -> tuple[Path, Path]:
    (tmp_path / ".research" / "runs").mkdir(parents=True)
    (tmp_path / ".paper").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "results").mkdir()
    (tmp_path / "figures").mkdir()
    (tmp_path / ".research" / "project_manifest.yml").write_text(
        f"project:\n  id: {project_id}\nproject_name: Hydro ABM\n", encoding="utf-8"
    )
    (tmp_path / "data" / "train.csv").write_text("id,split,val\n1,train,0.5\n2,test,0.8\n", encoding="utf-8")
    (tmp_path / "results" / "main.json").write_text(json.dumps({"n": 2, "metrics": {"auc": 0.9}}), encoding="utf-8")
    data_sha, _ = _sha256_size(tmp_path / "data" / "train.csv")
    res_sha, _ = _sha256_size(tmp_path / "results" / "main.json")
    (tmp_path / ".research" / "runs" / "run_01.json").write_text(
        json.dumps({
            "run_id": "run_01",
            "status": "completed",
            "inputs": [{"path": "data/train.csv", "sha256": data_sha}],
            "outputs": [{"path": "results/main.json", "sha256": res_sha}],
        }),
        encoding="utf-8",
    )
    svg = tmp_path / "figures" / "fig1.svg"
    svg.write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50"><text x="10" y="25">OK</text></svg>', encoding="utf-8")
    svg_sha, _ = _sha256_size(svg)
    (tmp_path / ".paper" / "claims.yml").write_text(
        "claims:\n  - id: C1\n    text: AUC reached 0.9\n    run_ids: [run_01]\n", encoding="utf-8"
    )
    (tmp_path / ".paper" / "figures.yml").write_text(
        "figures:\n"
        "  - id: Fig1\n"
        "    file: figures/fig1.svg\n"
        "    supports_claims: [C1]\n"
        f"    figure_sha256: {svg_sha}\n"
        "    print_width_in: 7\n"
        '    palette: ["#3B6FB6", "#C9740A"]\n',
        encoding="utf-8",
    )
    return tmp_path, svg


def test_schema_copies_are_byte_identical_and_valid() -> None:
    assert SCHEMA_A.read_bytes() == SCHEMA_B.read_bytes()
    assert FIG_SCHEMA_A.read_bytes() == FIG_SCHEMA_B.read_bytes()
    schema = json.loads(SCHEMA_A.read_text(encoding="utf-8"))
    assert schema["properties"]["schema_version"]["const"] == "analysis_verifier.v1"
    fig_schema = json.loads(FIG_SCHEMA_A.read_text(encoding="utf-8"))
    props = fig_schema["$defs"]["display"]["properties"]
    assert {"print_width_in", "min_print_pt", "palette"} <= set(props)
    assert "visual_audit" not in props
    assert "default" not in props["min_print_pt"]


def test_additive_audit_fields_and_reference_validator_pass_stale_missing_extra_escape(tmp_path: Path) -> None:
    root, _ = _make_project(tmp_path)
    out = root / ".research" / "analysis_audit.json"
    rep = verify_analysis(root, write_report=out)
    assert rep["verdict"] == "PASS", rep["findings"]
    assert rep["schema_version"] == "analysis_verifier.v1"
    assert rep["project_id"] == "hydro-abm"
    assert rep["project_scopes"] == ["hydro-abm"]
    assert all(item["path"] != ".research/analysis_audit.json" for item in rep["inputs_manifest"])
    jsonschema.Draft202012Validator(json.loads(SCHEMA_A.read_text(encoding="utf-8"))).validate(rep)
    assert _reference_validate_audit(rep, root, out) == []

    # Stale file detected
    (root / "data" / "train.csv").write_text("id,split,val\n1,train,0.9\n2,test,0.8\n", encoding="utf-8")
    assert any("ANALYSIS005: stale data/train.csv" in e for e in _reference_validate_audit(rep, root, out))
    (root / "data" / "train.csv").write_text("id,split,val\n1,train,0.5\n2,test,0.8\n", encoding="utf-8")

    # Missing file detected
    (root / "results" / "main.json").unlink()
    assert any("ANALYSIS005: missing/linked/escaped results/main.json" in e for e in _reference_validate_audit(rep, root, out))
    (root / "results" / "main.json").write_text(json.dumps({"n": 2, "metrics": {"auc": 0.9}}), encoding="utf-8")

    # Extra unrecorded file detected via discovery replay
    (root / ".research" / "runs" / "run_02.json").write_text("{}", encoding="utf-8")
    assert any("ANALYSIS006: unrecorded file .research/runs/run_02.json" in e for e in _reference_validate_audit(rep, root, out))
    (root / ".research" / "runs" / "run_02.json").unlink()

    # Unsafe paths rejected
    for bad in UNSAFE_VECTORS:
        assert not _is_safe_rel(bad), f"expected unsafe: {bad!r}"


def test_placeholder_project_id_becomes_null_and_scopes_exclude_it(tmp_path: Path) -> None:
    root, _ = _make_project(tmp_path, project_id="replace-with-project-id")
    rep = verify_analysis(root)
    assert rep["project_id"] is None
    assert rep["project_scopes"] == []


def test_figures_gate_detects_hash_mismatch_for_asset_script_and_source(tmp_path: Path) -> None:
    root, svg = _make_project(tmp_path)
    script = root / "figures" / "plot.py"
    script.write_text("# plot\n", encoding="utf-8")
    bad_sha = "0" * 64
    (root / ".paper" / "figures.yml").write_text(
        "figures:\n"
        "  - id: Fig1\n"
        "    file: figures/fig1.svg\n"
        "    supports_claims: [C1]\n"
        f'    figure_sha256: "{bad_sha}"\n'
        "    generating_script:\n"
        "      path: figures/plot.py\n"
        f'      sha256: "{bad_sha}"\n'
        "    source_data:\n"
        "      - path: data/train.csv\n"
        f'        sha256: "{bad_sha}"\n',
        encoding="utf-8",
    )
    rep = verify_analysis(root)
    assert rep["verdict"] == "FAIL"
    mismatches = [f for f in rep["findings"] if f["code"] == "FIGURES.HASH_MISMATCH"]
    assert {m["target"] for m in mismatches} == {"figures/fig1.svg", "figures/plot.py", "data/train.csv"}


def test_invalid_root_return_includes_additive_fields(tmp_path: Path) -> None:
    rep = verify_analysis(tmp_path / "does-not-exist")
    assert rep["verdict"] == "FAIL"
    assert rep["project_id"] is None
    assert rep["project_scopes"] == []
    assert rep["inputs_manifest"] == []
    assert isinstance(rep["inputs_digest"], str) and len(rep["inputs_digest"]) == 64
    assert rep["discovery"] == []


def test_reference_validator_rejects_windows_junction(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("Windows junction test")
    proj = tmp_path / "proj"
    outside = tmp_path / "outside"
    proj.mkdir()
    outside.mkdir()
    (outside / "secret.csv").write_text("x\n1\n", encoding="utf-8")
    junc = proj / "data"
    proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(outside)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    sha, size = _sha256_size(outside / "secret.csv")
    manifest = [{"path": "data/secret.csv", "sha256": sha, "size": size, "role": "data"}]
    rep = {
        "schema_version": "analysis_verifier.v1",
        "project_scopes": ["p1"],
        "inputs_manifest": manifest,
        "inputs_digest": hashlib.sha256(
            json.dumps([{"path": "data/secret.csv", "sha256": sha, "size": size}], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "discovery": [],
    }
    errs = _reference_validate_audit(rep, proj)
    assert any("ANALYSIS005: missing/linked/escaped data/secret.csv" in e for e in errs)


@pytest.mark.parametrize("initially_empty", [False, True])
def test_declared_directory_dataset_emits_discovery_rules_and_catches_new_file(tmp_path: Path, initially_empty: bool) -> None:
    root, _ = _make_project(tmp_path)
    raw_dir = root / "raw"
    raw_dir.mkdir()
    if not initially_empty:
        (raw_dir / "initial.csv").write_text("id,val\n1,0.5\n", encoding="utf-8")
    (root / ".research" / "data_dictionary.yml").write_text(
        "datasets:\n  - path: raw\n", encoding="utf-8"
    )
    rep = verify_analysis(root)
    assert {"root": "raw", "pattern": "*.csv"} in rep["discovery"]
    assert _reference_validate_audit(rep, root) == []

    # Post-audit file insertion in declared directory must trigger ANALYSIS006
    (raw_dir / "added_after.csv").write_text("id,val\n2,0.9\n", encoding="utf-8")
    errs = _reference_validate_audit(rep, root)
    assert any("ANALYSIS006: unrecorded file raw/added_after.csv" in e for e in errs), errs
    assert {"root": ".", "pattern": ".research/projects/*/.paper/claims.yml"} in rep["discovery"]
    assert {"root": ".", "pattern": ".research/projects/*/runs/*.json"} in rep["discovery"]


def test_missing_or_unsafe_hashed_figure_references_fail_closed(tmp_path: Path) -> None:
    root, _ = _make_project(tmp_path)
    fake_sha = "a" * 64
    (root / ".paper" / "figures.yml").write_text(
        "figures:\n"
        "  - id: Fig1\n"
        "    file: figures/fig1.svg\n"
        "    supports_claims: [C1]\n"
        "    generating_script:\n"
        "      path: figures/deleted_plot.py\n"
        f'      sha256: "{fake_sha}"\n'
        "    source_data:\n"
        "      - path: ../outside.csv\n"
        f'        sha256: "{fake_sha}"\n',
        encoding="utf-8",
    )
    rep = verify_analysis(root)
    assert rep["verdict"] == "FAIL"
    pairs = {(f["code"], f["target"]) for f in rep["findings"]}
    assert ("FIGURES.MISSING_ASSET", "figures/deleted_plot.py") in pairs, pairs
    assert ("FIGURES.PATH_ESCAPE", "Fig1:../outside.csv") in pairs, pairs


def test_runs_verified_artifacts_are_snapshotted_in_inputs_manifest(tmp_path: Path) -> None:
    root, _ = _make_project(tmp_path)
    (root / "scripts").mkdir()
    (root / "external_in").mkdir()
    (root / "artifacts").mkdir()
    fit_py = root / "scripts" / "fit.py"
    fit_py.write_text("print('fit')\n", encoding="utf-8")
    brief_md = root / ".research" / "design_brief.md"
    brief_md.write_text("# Design\n", encoding="utf-8")
    ext_in = root / "external_in" / "params.bin"
    ext_in.write_bytes(b"params-v1")
    nontab_out = root / "artifacts" / "model.bin"
    nontab_out.write_bytes(b"model-v1")
    (root / ".research" / "runs" / "run_01.json").write_text(
        json.dumps({
            "run_id": "run_01",
            "execution": {
                "status": "completed",
                "script_path": "scripts/fit.py",
                "script_sha256": _sha256_size(fit_py)[0],
            },
            "design_revision": {
                "brief_path": ".research/design_brief.md",
                "brief_sha256": _sha256_size(brief_md)[0],
            },
            "inputs": [{"path": "external_in/params.bin", "sha256": _sha256_size(ext_in)[0]}],
            "outputs": [{"path": "artifacts/model.bin", "sha256": _sha256_size(nontab_out)[0]}],
        }),
        encoding="utf-8",
    )
    rep = verify_analysis(root)
    schema = json.loads(SCHEMA_A.read_text(encoding="utf-8"))
    jsonschema.validate(rep, schema)
    recorded = {entry["path"] for entry in rep["inputs_manifest"]}
    assert {"scripts/fit.py", ".research/design_brief.md", "external_in/params.bin", "artifacts/model.bin"} <= recorded, recorded
    assert _reference_validate_audit(rep, root) == []

    fit_py.write_text("print('modified fit')\n", encoding="utf-8")
    errs = _reference_validate_audit(rep, root)
    assert any("ANALYSIS005: stale scripts/fit.py" in e for e in errs), errs
