"""Explicitly configured public skill bundle; no copied scientific rules."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import stat

from research_hub.locks import file_lock
from .core import WorkspaceError, atomic_json, file_hash, resolve_project_paper_authority, safe_path
from ._source_storage import reference as storage_reference, current_hash, coverage as storage_coverage


PREFIX = "skills/academic-writing-skills/"
MANUSCRIPT_ROLES = {"main_manuscript", "supplement", "reviewer_response"}
SCRIPTS = {
    "state": "audit_manuscript_state.py", "consistency": "audit_text_consistency.py",
    "prose": "audit_prose_patterns.py", "candidate": "audit_candidate_text.py",
    "docx": "audit_docx_structure.py", "regression": "run_regression_tests.py",
}


def check_alignment(workspace, project_id: str, state: dict) -> None:
    """Refuse stale binding without rewriting public manuscript authority."""
    if (not isinstance(state, dict) or not isinstance(state.get("project"), dict)
            or state["project"].get("id") != project_id):
        raise WorkspaceError("Manuscript state belongs to another project", "stale_alignment")
    artifacts = state.get("artifacts")
    contract = state.get("contract")
    if (not isinstance(artifacts, list) or not isinstance(contract, dict)
            or not isinstance(contract.get("questions"), list)
            or any(not isinstance(a, dict) or any(not isinstance(a.get(k), str) for k in ("id", "path", "role", "status")) for a in artifacts)
            or any(not isinstance(q, dict) or any(not isinstance(q.get(k), str) for k in ("id", "text")) for q in contract["questions"])):
        raise WorkspaceError("Malformed manuscript alignment; original state preserved", "stale_alignment")
    expected = {(a["id"], a["path"], a["role"]) for a in workspace.artifacts(project_id) if a["role"] in MANUSCRIPT_ROLES}
    actual = {(a.get("id"), a.get("path"), a.get("role")) for a in state.get("artifacts", []) if a.get("status") == "ACTIVE"}
    sources = state.get("authority_sources", [])
    if not isinstance(sources, list) or any(not isinstance(s, dict) or not isinstance(s.get("id"), str) for s in sources):
        raise WorkspaceError("Malformed manuscript authority sources", "stale_alignment")
    sources_by_id = {s["id"]: s for s in sources}
    for artifact in workspace.artifacts(project_id):
        if artifact["role"] not in MANUSCRIPT_ROLES:
            source = sources_by_id.get(artifact["id"], {})
            if (source.get("path_or_reference") != storage_reference(artifact) or not isinstance(source.get("scope"), list)
                    or artifact["role"] not in source["scope"]):
                raise WorkspaceError("Manuscript research authority alignment is stale; review existing state explicitly", "stale_alignment")
    questions = {(r["id"], r["data"]["text"]) for r in workspace.records(project_id) if r["kind"] == "question"}
    bound_questions = {(q.get("id"), q.get("text")) for q in state.get("contract", {}).get("questions", [])}
    if expected != actual or not questions.issubset(bound_questions):
        raise WorkspaceError("Manuscript alignment is stale. Review manuscript_state.json against project show, explicitly update intended artifact IDs/paths and questions, then bind again. Existing authority was preserved.", "stale_alignment")
    if "paper_authority" in state:
        recorded_pa = state.get("paper_authority")
        if not isinstance(recorded_pa, dict):
            raise WorkspaceError("Malformed manuscript paper authority", "stale_alignment")
        current_pa = resolve_project_paper_authority(
            workspace.root,
            project_id,
            project_meta=workspace.project(project_id),
            multi_project=len(workspace.list_projects()) > 1,
        )
        if (
            recorded_pa.get("scope") != current_pa.get("scope")
            or recorded_pa.get("status") != current_pa.get("status")
            or recorded_pa.get("relative_path") != current_pa.get("relative_path")
            or (recorded_pa.get("files") or {}) != (current_pa.get("files") or {})
        ):
            raise WorkspaceError("Manuscript .paper/ authority changed; review and rebind manuscript state.", "stale_alignment")


class WritingAdapter:
    def __init__(self, root=None):
        configured = str(root or os.environ.get("RESEARCH_HUB_WRITING_ADAPTER", "")).strip()
        if not configured:
            raise WorkspaceError("Configure a trusted public writing bundle with RESEARCH_HUB_WRITING_ADAPTER", "adapter_unavailable")
        original = Path(configured).expanduser().absolute()
        if original.is_symlink() or (original.exists() and getattr(original.lstat(), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise WorkspaceError("Writing bundle root must not be a symlink", "unsafe_path")
        self.root = original.resolve()
        manifest_path = safe_path(self.root, "adapter.json", exists=True)
        self.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (not isinstance(self.manifest, dict) or self.manifest.get("schema_version") != 1
                or self.manifest.get("id") != "academic-writing-skills"
                or not isinstance(self.manifest.get("adapter_version"), str)
                or not isinstance(self.manifest.get("operations"), dict)
                or any(not isinstance(value, dict) for value in self.manifest["operations"].values())
                or not isinstance(self.manifest.get("entrypoints"), dict)):
            raise WorkspaceError("Unsupported writing adapter contract", "adapter_invalid")
        files = self.manifest.get("files")
        if not isinstance(files, dict) or not files:
            raise WorkspaceError("Writing adapter has no verified files", "adapter_invalid")
        for relative, expected in files.items():
            if not isinstance(relative, str) or Path(relative).is_absolute() or "\\" in relative:
                raise WorkspaceError("Adapter paths must be relative portable paths", "adapter_invalid")
            if file_hash(safe_path(self.root, relative, exists=True)) != expected:
                raise WorkspaceError(f"Writing bundle changed: {relative}", "adapter_changed")
        for name, script in SCRIPTS.items():
            expected = PREFIX + "scripts/" + script
            if self.manifest.get("operations", {}).get(name, {}).get("script") != expected or expected not in files:
                raise WorkspaceError("Writing adapter operation does not match the supported public contract", "adapter_invalid")
        self.template_path = PREFIX + "assets/manuscript_state_template.json"
        if self.manifest.get("entrypoints", {}).get("state_template") != self.template_path or self.template_path not in files:
            raise WorkspaceError("Missing public manuscript state template", "adapter_invalid")
        self.sha256 = file_hash(manifest_path)
        for script in (self.root / PREFIX / "scripts").rglob("*.py"):
            relative = script.relative_to(self.root).as_posix()
            if relative not in files:
                raise WorkspaceError("Unverified Python file in writing script directory", "adapter_invalid")

    def instructions(self, skill: str) -> dict[str, str]:
        if skill not in {"academic-writing-skills", "paper-review"}:
            raise WorkspaceError("Unsupported writing skill")
        paths = [f"skills/{skill}/SKILL.md"]
        generic = ("universal-integrity.md", "state-and-authority.md", "lifecycle-and-routing.md",
                   "prose-and-citation-editing.md", "reviewer-red-team-and-release.md", "reviewer-response-workflow.md")
        if skill == "paper-review":
            generic = ("round-calibration.md", "display-notation-provenance.md", "overlay-contract.md")
        paths.extend(f"skills/{skill}/references/{name}" for name in generic)
        result = {}
        for path in paths:
            if path not in self.manifest["files"]:
                raise WorkspaceError("Writing bundle lacks required instructions", "adapter_invalid")
            result[path] = safe_path(self.root, path, exists=True).read_text(encoding="utf-8")
        return result

    def _initial_state(self, workspace, project_id: str) -> dict:
        project = workspace.project(project_id)
        state = json.loads(safe_path(self.root, self.template_path, exists=True).read_text(encoding="utf-8"))
        artifacts = workspace.artifacts(project_id)
        state["project"].update(id=project_id, title=project["title"], archetype=project["archetype"])
        if project.get("contribution_type") is not None:
            state["project"]["contribution_type"] = project["contribution_type"]
        # Manuscript artifacts are documents to edit/audit. Code, data and
        # figures remain authority sources and frozen task inputs, not prose.
        state["artifacts"] = [
            {"id": a["id"], "path": a["path"], "role": a["role"], "status": "ACTIVE",
             "required_for_release": a["role"] in {"main_manuscript", "supplement"}}
            for a in artifacts if a["role"] in MANUSCRIPT_ROLES
        ]
        state["authority_sources"] = [
            {"id": a["id"], "kind": "research_artifact", "path_or_reference": storage_reference(a),
             "scope": [a["role"]], "sha256": a["sha256"], "status": "UNVERIFIED", "last_verified": ""}
            for a in artifacts if a["role"] in {"analysis", "evidence", "figure", "table"}
        ]
        questions = [r for r in workspace.records(project_id) if r["kind"] == "question"]
        state["contract"]["questions"] = [{"id": r["id"], "text": r["data"]["text"], "lock": "SEMANTIC"} for r in questions]
        state["contract"]["task"] = project["goal"]
        state["alignment"] = [
            {"question_id": r["id"], "method": "", "evidence": "", "result": "",
             "interpretation": "", "limitation": "", "contribution": "", "status": "PLANNED"}
            for r in questions
        ]
        state["release"]["candidate_artifact_ids"] = [a["id"] for a in artifacts if a["role"] == "main_manuscript"]
        authority = resolve_project_paper_authority(
            workspace.root,
            project_id,
            project_meta=project,
            multi_project=len(workspace.list_projects()) > 1,
        )
        state["paper_authority"] = {
            "scope": authority["scope"],
            "status": authority["status"],
            "relative_path": authority.get("relative_path"),
            "files": dict(authority.get("files") or {}),
        }
        return state

    def bind(self, workspace, project_id: str) -> Path:
        workspace.project(project_id)
        path = safe_path(workspace.root, workspace.project_dir(project_id) / "manuscript_state.json")
        with file_lock(path):
            if path.exists():
                check_alignment(workspace, project_id, json.loads(path.read_text(encoding="utf-8")))
                return path
            state = self._initial_state(workspace, project_id)
            atomic_json(path, state, replace=False)
        return path

    def rebind(self, workspace, project_id: str) -> dict:
        project = workspace.project(project_id)
        path = safe_path(workspace.root, workspace.project_dir(project_id) / "manuscript_state.json")
        with file_lock(path):
            if not path.exists():
                state = self._initial_state(workspace, project_id)
                check_alignment(workspace, project_id, state)
                atomic_json(path, state, replace=False)
                return {
                    "ok": True,
                    "path": str(path),
                    "state": state,
                    "rebind_summary": {
                        "initialized": True,
                        "added_artifacts": len(state.get("artifacts", [])),
                        "superseded_artifacts": 0,
                        "added_questions": len(state.get("contract", {}).get("questions", [])),
                        "added_authority_sources": len(state.get("authority_sources", [])),
                        "reset_authority_sources": 0,
                        "paper_authority": state.get("paper_authority", {}),
                    },
                }

            state = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(state, dict) or not isinstance(state.get("project"), dict) or state["project"].get("id") != project_id:
                raise WorkspaceError("Manuscript state belongs to another project", "stale_alignment")
            if not isinstance(state.get("contract"), dict) or not isinstance(state.get("artifacts"), list):
                raise WorkspaceError("Malformed manuscript alignment; original state preserved", "stale_alignment")

            # Preserve human/skill-authored contract, alignment, sections, review_rounds, contribution_type.
            state["project"]["title"] = project["title"]
            state["project"]["archetype"] = project["archetype"]
            if project.get("contribution_type") is not None and state["project"].get("contribution_type") is None:
                state["project"]["contribution_type"] = project["contribution_type"]

            active_artifacts = workspace.artifacts(project_id)
            active_ms = {a["id"]: a for a in active_artifacts if a["role"] in MANUSCRIPT_ROLES}
            non_ms = {a["id"]: a for a in active_artifacts if a["role"] not in MANUSCRIPT_ROLES}

            superseded_artifacts = 0
            added_artifacts = 0
            updated_artifacts: list[dict] = []
            seen_ms_ids: set[str] = set()
            for entry in state.get("artifacts", []):
                if not isinstance(entry, dict):
                    raise WorkspaceError("Malformed manuscript artifact entry", "stale_alignment")
                art_id = entry.get("id")
                if art_id in active_ms:
                    art = active_ms[art_id]
                    merged = dict(entry)
                    merged.update(
                        id=art["id"],
                        path=art["path"],
                        role=art["role"],
                        status="ACTIVE",
                        required_for_release=art["role"] in {"main_manuscript", "supplement"},
                    )
                    updated_artifacts.append(merged)
                    seen_ms_ids.add(art_id)
                else:
                    merged = dict(entry)
                    if merged.get("status") == "ACTIVE":
                        merged["status"] = "SUPERSEDED"
                        superseded_artifacts += 1
                    updated_artifacts.append(merged)
            for art_id, art in active_ms.items():
                if art_id not in seen_ms_ids:
                    updated_artifacts.append({
                        "id": art["id"],
                        "path": art["path"],
                        "role": art["role"],
                        "status": "ACTIVE",
                        "required_for_release": art["role"] in {"main_manuscript", "supplement"},
                    })
                    added_artifacts += 1
            state["artifacts"] = updated_artifacts

            existing_sources = state.get("authority_sources", [])
            if not isinstance(existing_sources, list):
                raise WorkspaceError("Malformed manuscript authority sources", "stale_alignment")
            updated_sources: list[dict] = []
            seen_source_ids: set[str] = set()
            added_authority_sources = 0
            reset_authority_sources = 0
            for entry in existing_sources:
                if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                    raise WorkspaceError("Malformed manuscript authority source entry", "stale_alignment")
                src_id = entry["id"]
                seen_source_ids.add(src_id)
                if src_id in non_ms:
                    art = non_ms[src_id]
                    ref = storage_reference(art)
                    changed = (
                        not art.get("current", False)
                        or entry.get("path_or_reference") != ref
                        or not isinstance(entry.get("scope"), list)
                        or art["role"] not in entry["scope"]
                        or ("sha256" in entry and entry["sha256"] != art["sha256"])
                    )
                    merged = dict(entry)
                    merged["path_or_reference"] = ref
                    merged["scope"] = sorted({*entry.get("scope", []), art["role"]}) if isinstance(entry.get("scope"), list) else [art["role"]]
                    merged["sha256"] = art["sha256"]
                    if changed:
                        merged["status"] = "UNVERIFIED"
                        merged["last_verified"] = ""
                        reset_authority_sources += 1
                    updated_sources.append(merged)
                else:
                    merged = dict(entry)
                    if merged.get("kind") == "research_artifact" and merged.get("status") != "UNVERIFIED":
                        merged["status"] = "UNVERIFIED"
                        merged["last_verified"] = ""
                        reset_authority_sources += 1
                    updated_sources.append(merged)
            for art_id, art in non_ms.items():
                if art_id not in seen_source_ids:
                    updated_sources.append({
                        "id": art["id"],
                        "kind": "research_artifact",
                        "path_or_reference": storage_reference(art),
                        "scope": [art["role"]],
                        "sha256": art["sha256"],
                        "status": "UNVERIFIED",
                        "last_verified": "",
                    })
                    added_authority_sources += 1
            state["authority_sources"] = updated_sources

            contract = state.setdefault("contract", {})
            existing_qs = contract.get("questions")
            if not isinstance(existing_qs, list):
                raise WorkspaceError("Malformed manuscript contract questions", "stale_alignment")
            existing_qs = list(existing_qs)
            existing_q_pairs = {(q.get("id"), q.get("text")) for q in existing_qs if isinstance(q, dict)}
            existing_q_ids = {q.get("id") for q in existing_qs if isinstance(q, dict)}
            alignment = state.get("alignment")
            if not isinstance(alignment, list):
                alignment = []
            else:
                alignment = list(alignment)
            aligned_q_ids = {row.get("question_id") for row in alignment if isinstance(row, dict)}
            added_questions = 0
            for q_rec in [r for r in workspace.records(project_id) if r["kind"] == "question"]:
                pair = (q_rec["id"], q_rec["data"]["text"])
                if pair not in existing_q_pairs:
                    if q_rec["id"] in existing_q_ids:
                        for q_item in existing_qs:
                            if isinstance(q_item, dict) and q_item.get("id") == q_rec["id"]:
                                q_item["text"] = q_rec["data"]["text"]
                    else:
                        existing_qs.append({"id": q_rec["id"], "text": q_rec["data"]["text"], "lock": "SEMANTIC"})
                        existing_q_ids.add(q_rec["id"])
                    if q_rec["id"] not in aligned_q_ids:
                        alignment.append({
                            "question_id": q_rec["id"],
                            "method": "",
                            "evidence": "",
                            "result": "",
                            "interpretation": "",
                            "limitation": "",
                            "contribution": "",
                            "status": "PLANNED",
                        })
                        aligned_q_ids.add(q_rec["id"])
                    added_questions += 1
            contract["questions"] = existing_qs
            state["alignment"] = alignment

            authority = resolve_project_paper_authority(
                workspace.root,
                project_id,
                project_meta=project,
                multi_project=len(workspace.list_projects()) > 1,
            )
            state["paper_authority"] = {
                "scope": authority["scope"],
                "status": authority["status"],
                "relative_path": authority.get("relative_path"),
                "files": dict(authority.get("files") or {}),
            }

            release = state.setdefault("release", {})
            if not isinstance(release, dict):
                release = {}
                state["release"] = release
            release["candidate_artifact_ids"] = [a["id"] for a in active_artifacts if a["role"] == "main_manuscript"]

            check_alignment(workspace, project_id, state)
            atomic_json(path, state, replace=True)
        return {
            "ok": True,
            "path": str(path),
            "state": state,
            "rebind_summary": {
                "initialized": False,
                "added_artifacts": added_artifacts,
                "superseded_artifacts": superseded_artifacts,
                "added_questions": added_questions,
                "added_authority_sources": added_authority_sources,
                "reset_authority_sources": reset_authority_sources,
                "paper_authority": state["paper_authority"],
            },
        }

    def audit(self, workspace, project_id: str, operation: str = "state", candidate: str | None = None) -> dict:
        if operation not in SCRIPTS:
            raise WorkspaceError("Unsupported writing check")
        # Recheck bytes immediately before execution. Trust comes from explicit
        # operator configuration, not self-asserted hashes in an arbitrary URL.
        verified = WritingAdapter(self.root)
        state = self.bind(workspace, project_id)
        document = json.loads(state.read_text(encoding="utf-8"))
        inputs = workspace.artifacts(project_id)
        checked = {storage_reference(a): a["sha256"] for a in inputs}
        if any(not a["current"] for a in workspace.artifacts(project_id)):
            raise WorkspaceError("Registered input changed before manuscript check", "stale_input")
        state_hash = file_hash(state)
        if candidate:
            checked[candidate] = file_hash(safe_path(workspace.root, candidate, exists=True))
        for artifact in document.get("artifacts", []):
            safe_path(workspace.root, artifact["path"])
        script = safe_path(self.root, PREFIX + "scripts/" + SCRIPTS[operation], exists=True)
        # Isolated mode omits even the script directory. Restore ONLY the
        # verified public helper directory so sibling audit imports work.
        bootstrap = "import runpy,sys; sys.path.insert(0,sys.argv[1]); sys.argv=sys.argv[2:]; runpy.run_path(sys.argv[0],run_name='__main__')"
        args = [sys.executable, "-I", "-c", bootstrap, str(script.parent), str(script)]
        if operation in {"state", "consistency", "prose"}:
            args += [str(state), "--project-root", str(workspace.root), "--json"]
        elif operation == "candidate":
            if not candidate:
                raise WorkspaceError("Candidate check requires an exact file")
            args += [str(state), str(safe_path(workspace.root, candidate, exists=True)), "--json"]
        elif operation == "docx":
            paths = [str(safe_path(workspace.root, a["path"], exists=True)) for a in workspace.artifacts(project_id) if a.get("path", "").lower().endswith(".docx")]
            if not paths:
                raise WorkspaceError("No registered DOCX artifact")
            args += [*paths, "--json"]
        try:
            result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=90, cwd=workspace.root, shell=False)
        except subprocess.TimeoutExpired as exc:
            raise WorkspaceError("Writing check timed out; no PASS recorded", "timeout") from exc
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise WorkspaceError("Writing check returned invalid JSON; no PASS recorded", "invalid_output") from exc
        if not isinstance(report, (dict, list)):
            raise WorkspaceError("Writing check returned an invalid report", "invalid_output")
        if (file_hash(state) != state_hash or any(current_hash(workspace, a) != a["sha256"] for a in inputs)
                or (candidate and file_hash(safe_path(workspace.root, candidate, exists=True)) != checked[candidate])):
            raise WorkspaceError("Input changed during manuscript check; report is stale", "stale_input")
        outcome = {"ok": result.returncode == 0, "operation": operation, "report": report,
                "exit_code": result.returncode, "adapter_sha256": verified.sha256,
                "checked_artifacts": checked, "manuscript_state_sha256": state_hash,
                "semantic_acceptance": "not_performed"}
        coverage = [storage_coverage(a) for a in inputs if "storage" in a]
        if coverage:
            outcome["source_coverage"] = coverage
        return outcome

    def _run_verified_script(self, verified: WritingAdapter, workspace, script_name: str, script_args: list[str], *, label: str) -> tuple[int, dict | list]:
        rel_script = PREFIX + "scripts/" + script_name
        if rel_script not in verified.manifest.get("files", {}):
            raise WorkspaceError(f"Writing bundle lacks required script {script_name}", "adapter_invalid")
        script = safe_path(verified.root, rel_script, exists=True)
        bootstrap = "import runpy,sys; sys.path.insert(0,sys.argv[1]); sys.argv=sys.argv[2:]; runpy.run_path(sys.argv[0],run_name='__main__')"
        args = [sys.executable, "-I", "-c", bootstrap, str(script.parent), str(script), *script_args]
        try:
            result = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=90, cwd=workspace.root, shell=False)
        except subprocess.TimeoutExpired as exc:
            raise WorkspaceError(f"{label} timed out; no PASS recorded", "timeout") from exc
        raw_out = result.stdout.strip()
        if not raw_out and result.stderr.strip():
            try:
                err_obj = json.loads(result.stderr)
                if isinstance(err_obj, dict) and err_obj.get("error"):
                    raise WorkspaceError(f"{label} failed: {err_obj['error']}", "invalid_request")
            except json.JSONDecodeError:
                pass
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise WorkspaceError(f"{label} returned invalid JSON; no PASS recorded", "invalid_output") from exc
        if not isinstance(report, (dict, list)):
            raise WorkspaceError(f"{label} returned an invalid report", "invalid_output")
        return result.returncode, report

    def build_envelope(
        self,
        workspace,
        project_id: str,
        *,
        manuscript: str | None = None,
        target: str | None = None,
        mode: str = "revise",
        task: str | None = None,
        companion: list[str] | None = None,
        max_tokens: int = 4500,
    ) -> dict:
        if mode not in {"plan", "draft", "revise", "proofread", "review"}:
            raise WorkspaceError("Unsupported envelope mode; choose plan, draft, revise, proofread, or review")
        if type(max_tokens) is not int or max_tokens <= 0:
            raise WorkspaceError("max_tokens must be a positive integer")
        verified = WritingAdapter(self.root)
        project = workspace.project(project_id)
        authority = resolve_project_paper_authority(
            workspace.root,
            project_id,
            project_meta=project,
            multi_project=len(workspace.list_projects()) > 1,
        )
        if authority["status"] == "ambiguous":
            raise WorkspaceError(authority["warning"], "ambiguous_paper_authority")
        state = self.bind(workspace, project_id)
        if manuscript is not None:
            if not isinstance(manuscript, str) or not manuscript.strip():
                raise WorkspaceError("manuscript path must be a non-empty relative path")
            manuscript_path = safe_path(workspace.root, manuscript, exists=True)
        else:
            main_arts = [a for a in workspace.artifacts(project_id) if a["role"] == "main_manuscript"]
            if not main_arts:
                raise WorkspaceError("No registered main_manuscript artifact", "missing_file")
            manuscript_path = safe_path(workspace.root, main_arts[0]["path"], exists=True)

        checked_files: dict[str, str] = {
            manuscript_path.relative_to(workspace.root).as_posix(): file_hash(manuscript_path),
        }
        state_hash = file_hash(state)

        script_args = [
            str(manuscript_path),
            "--state", str(state),
            "--mode", mode,
            "--max-tokens", str(max_tokens),
            "--json",
        ]
        if authority["status"] == "active" and authority.get("relative_path"):
            paper_dir = safe_path(workspace.root, authority["relative_path"])
            script_args += ["--paper-dir", str(paper_dir)]
        if target is not None:
            if not isinstance(target, str) or not target.strip():
                raise WorkspaceError("target must be a non-empty string")
            script_args += ["--target", target]
        if task is not None:
            if not isinstance(task, str) or not task.strip():
                raise WorkspaceError("task must be a non-empty string")
            script_args += ["--task", task]
        if companion is not None:
            if not isinstance(companion, list) or any(not isinstance(c, str) or not c.strip() for c in companion):
                raise WorkspaceError("companion must be a list of relative file paths")
            if companion:
                script_args.append("--companion")
                for rel_c in companion:
                    resolved_c = safe_path(workspace.root, rel_c, exists=True)
                    checked_files[resolved_c.relative_to(workspace.root).as_posix()] = file_hash(resolved_c)
                    script_args.append(str(resolved_c))

        returncode, report = self._run_verified_script(
            verified, workspace, "build_context_envelope.py", script_args, label="Envelope builder"
        )
        if file_hash(state) != state_hash or any(
            file_hash(safe_path(workspace.root, rel, exists=True)) != expected
            for rel, expected in checked_files.items()
        ):
            raise WorkspaceError("Input changed during envelope build; output is stale", "stale_input")
        return {
            "ok": returncode == 0,
            "exit_code": returncode,
            "report": report,
            "adapter_sha256": verified.sha256,
            "paper_authority": authority,
            "manuscript_state_sha256": state_hash,
            "checked_files": checked_files,
            "semantic_acceptance": "not_performed",
        }

    def verify_numbers(
        self,
        workspace,
        project_id: str,
        *,
        mode: str = "curated_salience",
        before: str | None = None,
        after: str | None = None,
        reply_json: str | None = None,
        source: list[str] | None = None,
        spine: str | None = None,
    ) -> dict:
        if mode not in {"strict_preservation", "curated_salience"}:
            raise WorkspaceError("Unsupported verify-numbers mode; choose strict_preservation or curated_salience")
        workspace.project(project_id)
        if mode == "strict_preservation" and (not isinstance(before, str) or not before.strip()):
            raise WorkspaceError("strict_preservation requires a before file")
        if after is None and reply_json is None:
            raise WorkspaceError("Provide either after or reply_json")
        verified = WritingAdapter(self.root)
        checked_files: dict[str, str] = {}
        script_args = ["--mode", mode, "--json"]
        if before is not None:
            if not isinstance(before, str) or not before.strip():
                raise WorkspaceError("before must be a non-empty relative path")
            p_before = safe_path(workspace.root, before, exists=True)
            checked_files[p_before.relative_to(workspace.root).as_posix()] = file_hash(p_before)
            script_args += ["--before", str(p_before)]
        if after is not None:
            if not isinstance(after, str) or not after.strip():
                raise WorkspaceError("after must be a non-empty relative path")
            p_after = safe_path(workspace.root, after, exists=True)
            checked_files[p_after.relative_to(workspace.root).as_posix()] = file_hash(p_after)
            script_args += ["--after", str(p_after)]
        if reply_json is not None:
            if not isinstance(reply_json, str) or not reply_json.strip():
                raise WorkspaceError("reply_json must be a non-empty relative path")
            p_reply = safe_path(workspace.root, reply_json, exists=True)
            checked_files[p_reply.relative_to(workspace.root).as_posix()] = file_hash(p_reply)
            script_args += ["--reply-json", str(p_reply)]
        if source is not None:
            if not isinstance(source, list) or any(not isinstance(s, str) or not s.strip() for s in source):
                raise WorkspaceError("source must be a list of relative file paths")
            if source:
                script_args.append("--source")
                for rel_s in source:
                    p_src = safe_path(workspace.root, rel_s, exists=True)
                    checked_files[p_src.relative_to(workspace.root).as_posix()] = file_hash(p_src)
                    script_args.append(str(p_src))
        if spine is not None:
            if not isinstance(spine, str) or not spine.strip():
                raise WorkspaceError("spine must be a non-empty relative path")
            p_spine = safe_path(workspace.root, spine, exists=True)
            checked_files[p_spine.relative_to(workspace.root).as_posix()] = file_hash(p_spine)
            script_args += ["--spine", str(p_spine)]

        returncode, report = self._run_verified_script(
            verified, workspace, "verify_delegate_numbers.py", script_args, label="Delegate number verifier"
        )
        if any(
            file_hash(safe_path(workspace.root, rel, exists=True)) != expected
            for rel, expected in checked_files.items()
        ):
            raise WorkspaceError("Input changed during number verification; report is stale", "stale_input")
        return {
            "ok": returncode == 0,
            "exit_code": returncode,
            "mode": mode,
            "report": report,
            "adapter_sha256": verified.sha256,
            "checked_files": checked_files,
            "semantic_acceptance": "not_performed",
        }


def writing_capability() -> dict:
    try:
        adapter = WritingAdapter()
        return {"status": "available", "message": f"Verified writing adapter {adapter.manifest['adapter_version']}", "sha256": adapter.sha256}
    except (WorkspaceError, OSError, ValueError, TypeError) as exc:
        return {"status": "unavailable", "message": str(exc)}
