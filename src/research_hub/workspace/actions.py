"""Hash-bound local delivery actions with durable receipts and reconciliation.

This first workspace action is a new delivery ZIP, not a publication, a cloud
upload, or an edit to canonical Word/LaTeX files. Other integrations must enter
this lifecycle before claiming its protection.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import uuid
import zipfile

from .core import WorkspaceError, digest, encoded, file_hash, now, safe_path
from .tasks import TaskService, _LOCAL_HUMAN


_RESTRICTED_ABSTRACT_FILES = frozenset({
    "selected-source.txt",
    "raw-draft-response.json",
    "draft-response.json",
    "draft.md",
})


def _has_restricted_abstract_filename(rel_path: str) -> bool:
    return "/" in rel_path and rel_path.rsplit("/", 1)[-1] in _RESTRICTED_ABSTRACT_FILES


def _is_restricted_art_path(op: str | None, rel_path: str) -> bool:
    return op == "paper-abstract-draft" and _has_restricted_abstract_filename(rel_path)


def _is_origin_restricted(
    path: str,
    op: str | None,
    restricted_paths: set[str],
    abs_prefixes: tuple[str, ...],
) -> bool:
    return (
        _is_restricted_art_path(op, path)
        or path in restricted_paths
        or (any(path.startswith(px) for px in abs_prefixes) and _has_restricted_abstract_filename(path))
    )


class ActionService:
    def __init__(self, workspace):
        self.workspace = workspace

    def _workspace_restricted_abstract_paths(self) -> tuple[set[str], tuple[str, ...]]:
        """Collect all artifact paths and proposal prefixes owned by paper-abstract-draft tasks."""
        restricted_paths: set[str] = set()
        abs_prefixes: list[str] = []
        with self.workspace.db() as connection:
            for row_id, row_body in connection.execute("SELECT id, body FROM tasks"):
                doc = json.loads(row_body)
                if doc.get("operation") != "paper-abstract-draft":
                    continue
                abs_prefixes.append(f"proposals/{row_id}-")
                for req_group in (
                    (doc.get("request") or {}).get("artifacts") or [],
                    ((doc.get("request") or {}).get("revision_context") or {}).get("artifacts") or [],
                ):
                    for art in req_group:
                        if isinstance(art, dict):
                            art_path = str(art.get("path") or "").strip()
                            if art_path:
                                restricted_paths.add(art_path)
                for art in (doc.get("result") or {}).get("artifacts") or []:
                    if isinstance(art, dict):
                        art_path = str(art.get("path") or "").strip()
                        if art_path and _is_restricted_art_path("paper-abstract-draft", art_path):
                            restricted_paths.add(art_path)
                for att in doc.get("attempts") or []:
                    if isinstance(att, dict) and isinstance(att.get("result"), dict):
                        for art in att["result"].get("artifacts") or []:
                            if isinstance(art, dict):
                                art_path = str(art.get("path") or "").strip()
                                if art_path and _is_restricted_art_path("paper-abstract-draft", art_path):
                                    restricted_paths.add(art_path)
        return restricted_paths, tuple(abs_prefixes)

    @staticmethod
    def _verify_approved_decision_binding(action: dict) -> None:
        """Verify at least one recorded human accept decision matches the current action_hash."""
        decisions = action.get("decisions")
        expected_hash = action.get("action_hash")
        if not isinstance(decisions, list) or not any(
            isinstance(dec, dict)
            and dec.get("gate") == "local_delivery"
            and dec.get("decision") == "accept"
            and dec.get("affected_action_hash") == expected_hash
            for dec in decisions
        ):
            raise WorkspaceError("Action approval decision does not match current packet hash", "stale_decision")

    def get(self, action_id: str, db=None) -> dict:
        if db is None:
            with self.workspace.db() as connection:
                return self.get(action_id, connection)
        row = db.execute("SELECT body FROM actions WHERE id=?", (action_id,)).fetchone()
        if row is None:
            raise WorkspaceError("Unknown action", "not_found")
        return json.loads(row[0])

    def _save(self, db, action):
        action["updated_at"] = now()
        db.execute("UPDATE actions SET body=? WHERE id=?", (encoded(action), action["id"]))

    def prepare_delivery(
        self,
        project_id: str,
        *,
        task_ids: list[str],
        include_restricted_sources: bool = False,
    ) -> dict:
        if not isinstance(include_restricted_sources, bool):
            raise WorkspaceError("include_restricted_sources must be a boolean", "invalid_request")
        if not isinstance(task_ids, list) or not task_ids or len(set(task_ids)) != len(task_ids):
            raise WorkspaceError("Delivery requires distinct accepted task IDs")
        project = self.workspace.project(project_id)
        tasks = TaskService(self.workspace)
        selected = [tasks.get(task_id) for task_id in task_ids]
        for task in selected:
            if task["project_id"] != project_id or task["status"] != "completed" or task["result"]["semantic_acceptance"] != "accept":
                raise WorkspaceError("Only human-accepted tasks from this project can be delivered", "acceptance_required")
            tasks.check_inputs(task)
            try:
                tasks._check_output_artifacts(task)
            except WorkspaceError as exc:
                msg = str(exc)
                if msg.startswith("Candidate changed"):
                    raise WorkspaceError("Accepted candidate changed", "stale_candidate") from exc
                raise
            binding_reasons = [
                r
                for r in task.get("freshness", {}).get("reasons", [])
                if r.get("code") == "proposal-binding-changed"
            ]
            if binding_reasons:
                raise WorkspaceError(binding_reasons[0]["message"], "stale_candidate")
        files = {}
        restricted_local_receipts = {}
        origin_restricted, abs_prefixes = self._workspace_restricted_abstract_paths()
        for task in selected:
            op = task.get("operation")
            for item in task["result"]["artifacts"]:
                path, checksum = item["path"], item["sha256"]
                resolved_path = safe_path(self.workspace.root, path, exists=True)
                if file_hash(resolved_path) != checksum:
                    raise WorkspaceError("Accepted candidate changed", "stale_candidate")
                is_restricted = _is_origin_restricted(path, op, origin_restricted, abs_prefixes)
                if is_restricted and not include_restricted_sources:
                    restricted_local_receipts[path] = checksum
                    continue
                if path in files and files[path] != checksum:
                    raise WorkspaceError("Accepted tasks refer to conflicting candidate revisions", "stale_candidate")
                files[path] = checksum
        if not files:
            raise WorkspaceError("Register exact candidate files in the accepted task result before delivery", "candidate_required")
        # Delivery is an accepted proposal handoff, not a claim that the public
        # skill's manuscript release checks have all passed.
        sanitized_tasks: list[dict] = []
        for item in selected:
            if include_restricted_sources:
                sanitized_tasks.append(deepcopy(item))
                continue
            op = item.get("operation")
            req = item.get("request") or {}
            sanitized_req: dict = {
                key: deepcopy(req[key])
                for key in ("skill", "topic", "revision")
                if key in req
            }
            if "revision_instruction" in req:
                sanitized_req["revision_instruction"] = (
                    "[redacted from external delivery]"
                    if op == "paper-abstract-draft"
                    else deepcopy(req["revision_instruction"])
                )
            if isinstance(req.get("artifacts"), list):
                sanitized_req["artifacts"] = [
                    deepcopy(art)
                    for art in req["artifacts"]
                    if not (
                        isinstance(art, dict)
                        and _is_origin_restricted(str(art.get("path") or ""), op, origin_restricted, abs_prefixes)
                    )
                ]
            if isinstance(req.get("research_draft"), dict):
                rd_copy = {
                    k: deepcopy(v)
                    for k, v in req["research_draft"].items()
                    if k != "source_pack"
                }
                if isinstance(req["research_draft"].get("source_pack"), dict):
                    sp_copy = deepcopy(req["research_draft"]["source_pack"])
                    if "text" in sp_copy:
                        sp_copy["text"] = "[redacted from external delivery; verified locally via restricted_local_receipts]"
                    rd_copy["source_pack"] = sp_copy
                sanitized_req["research_draft"] = rd_copy
            if isinstance(req.get("revision_context"), dict):
                rc = req["revision_context"]
                rc_copy: dict = {}
                if "reviewed_action_hash" in rc:
                    rc_copy["reviewed_action_hash"] = rc["reviewed_action_hash"]
                if "prose" in rc:
                    rc_copy["prose"] = "[redacted from external delivery; verified locally via restricted_local_receipts]"
                if isinstance(rc.get("artifacts"), list):
                    rc_copy["artifacts"] = [
                        deepcopy(art)
                        for art in rc["artifacts"]
                        if not (
                            isinstance(art, dict)
                            and _is_origin_restricted(str(art.get("path") or ""), op, origin_restricted, abs_prefixes)
                        )
                    ]
                sanitized_req["revision_context"] = rc_copy
            res = item.get("result") or {}
            sanitized_res = {
                "semantic_acceptance": res.get("semantic_acceptance"),
                "prose": (
                    "[redacted from external delivery; verified locally via restricted_local_receipts]"
                    if op == "paper-abstract-draft"
                    else res.get("prose")
                ),
                "artifacts": [
                    deepcopy(art)
                    for art in (res.get("artifacts") or [])
                    if not (
                        isinstance(art, dict)
                        and _is_origin_restricted(str(art.get("path") or ""), op, origin_restricted, abs_prefixes)
                    )
                ],
            }
            sanitized_attempts = []
            for att in item.get("attempts") or []:
                if not isinstance(att, dict):
                    continue
                att_res = att.get("result") or {}
                att_dec = deepcopy(att.get("decision"))
                if op == "paper-abstract-draft" and isinstance(att_dec, dict) and "rationale" in att_dec:
                    att_dec["rationale"] = "[redacted from external delivery]"
                sanitized_attempts.append(
                    {
                        "decision": att_dec,
                        "execution_provenance": deepcopy(att.get("execution_provenance")),
                        "result": {
                            "semantic_acceptance": att_res.get("semantic_acceptance"),
                            "prose": (
                                "[redacted from external delivery]"
                                if op == "paper-abstract-draft"
                                else att_res.get("prose")
                            ),
                        },
                    }
                )
            sanitized_tasks.append(
                {
                    "id": item.get("id"),
                    "project_id": item.get("project_id"),
                    "operation": op,
                    "mode": item.get("mode"),
                    "status": item.get("status"),
                    "action_hash": item.get("action_hash"),
                    "request": sanitized_req,
                    "result": sanitized_res,
                    "attempts": sanitized_attempts,
                }
            )
        packet = {
            "schema_version": 1,
            "kind": "accepted-proposal-delivery",
            "project": project,
            "tasks": sanitized_tasks,
            "files": files,
            "restricted_local_receipts": restricted_local_receipts,
            "include_restricted_sources": bool(include_restricted_sources),
            "release_authorization": "not_publication_authorization",
        }
        for path, sha256 in files.items():
            if file_hash(safe_path(self.workspace.root, path, exists=True)) != sha256:
                raise WorkspaceError("Accepted candidate changed", "stale_candidate")
        action_hash = digest(packet)
        with self.workspace.db(write=True) as db:
            for row in db.execute("SELECT body FROM actions WHERE project=?", (project_id,)):
                existing = json.loads(row[0])
                if existing["action_hash"] == action_hash:
                    return existing
            action = {"id": uuid.uuid4().hex, "project_id": project_id, "kind": "delivery_bundle", "status": "awaiting_human",
                      "action_hash": action_hash, "packet": packet, "decisions": [], "receipt": None, "updated_at": now()}
            db.execute("INSERT INTO actions VALUES (?,?,?)", (action["id"], project_id, encoded(action)))
        return action

    def _verify_current_delivery_policy(self, packet: Any, tasks: TaskService) -> None:
        """Enforce v1.5.0 restriction metadata, origin provenance, and live task parity before approval or ZIP assembly."""
        legacy_msg = "Delivery bundle predates current source-restriction policy; prepare and approve a fresh delivery"
        if not isinstance(packet, dict):
            raise WorkspaceError(legacy_msg, "stale_decision")
        packet_tasks = packet.get("tasks")
        packet_files = packet.get("files")
        if not isinstance(packet_tasks, list) or not isinstance(packet_files, dict):
            raise WorkspaceError(legacy_msg, "stale_decision")
        include_restricted = packet.get("include_restricted_sources")
        restricted_receipts = packet.get("restricted_local_receipts")
        abstract_entries: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for t_entry in packet_tasks:
            if not isinstance(t_entry, dict) or not isinstance(t_entry.get("id"), str) or not t_entry["id"]:
                raise WorkspaceError(legacy_msg, "stale_decision")
            live_task = tasks.get(t_entry["id"])
            live_op = live_task.get("operation")
            if not isinstance(live_op, str) or not live_op or t_entry.get("operation") != live_op:
                raise WorkspaceError(legacy_msg, "stale_decision")
            if live_op == "paper-abstract-draft":
                abstract_entries.append((t_entry, live_task))
        origin_restricted, abs_prefixes = self._workspace_restricted_abstract_paths()
        if not abstract_entries:
            if "include_restricted_sources" in packet and not isinstance(include_restricted, bool):
                raise WorkspaceError(legacy_msg, "stale_decision")
            if "restricted_local_receipts" in packet and not isinstance(restricted_receipts, dict):
                raise WorkspaceError(legacy_msg, "stale_decision")
            if include_restricted is not True:
                for p_file in packet_files.keys():
                    if not isinstance(p_file, str) or _is_origin_restricted(p_file, None, origin_restricted, abs_prefixes):
                        raise WorkspaceError(legacy_msg, "stale_decision")
                for t_entry in packet_tasks:
                    res = t_entry.get("result")
                    if isinstance(res, dict):
                        for art in res.get("artifacts") or []:
                            if isinstance(art, dict) and _is_origin_restricted(str(art.get("path") or ""), None, origin_restricted, abs_prefixes):
                                raise WorkspaceError(legacy_msg, "stale_decision")
                    req = t_entry.get("request")
                    if isinstance(req, dict):
                        for art in req.get("artifacts") or []:
                            if isinstance(art, dict) and _is_origin_restricted(str(art.get("path") or ""), None, origin_restricted, abs_prefixes):
                                raise WorkspaceError(legacy_msg, "stale_decision")
                        rc = req.get("revision_context")
                        if isinstance(rc, dict):
                            for art in rc.get("artifacts") or []:
                                if isinstance(art, dict) and _is_origin_restricted(str(art.get("path") or ""), None, origin_restricted, abs_prefixes):
                                    raise WorkspaceError(legacy_msg, "stale_decision")
            return
        if not isinstance(include_restricted, bool) or not isinstance(restricted_receipts, dict):
            raise WorkspaceError(legacy_msg, "stale_decision")
        if include_restricted:
            return
        for p_file in packet_files.keys():
            if not isinstance(p_file, str) or _is_origin_restricted(p_file, None, origin_restricted, abs_prefixes):
                raise WorkspaceError(legacy_msg, "stale_decision")
        restricted_paths_for_bundle: set[str] = set()
        for t_entry, live_task in abstract_entries:
            for art in (live_task.get("result") or {}).get("artifacts") or []:
                if isinstance(art, dict):
                    art_path = str(art.get("path") or "")
                    if _is_origin_restricted(art_path, "paper-abstract-draft", origin_restricted, abs_prefixes):
                        restricted_paths_for_bundle.add(art_path)
                        if art_path not in restricted_receipts:
                            raise WorkspaceError(legacy_msg, "stale_decision")
            for art in ((live_task.get("request") or {}).get("artifacts") or []):
                if isinstance(art, dict):
                    art_path = str(art.get("path") or "")
                    if _is_origin_restricted(art_path, "paper-abstract-draft", origin_restricted, abs_prefixes):
                        restricted_paths_for_bundle.add(art_path)
            for att in live_task.get("attempts") or []:
                if isinstance(att, dict):
                    att_res = att.get("result")
                    if isinstance(att_res, dict):
                        for art in att_res.get("artifacts") or []:
                            if isinstance(art, dict):
                                art_path = str(art.get("path") or "")
                                if _is_origin_restricted(art_path, "paper-abstract-draft", origin_restricted, abs_prefixes):
                                    restricted_paths_for_bundle.add(art_path)
            t_prefix = f"proposals/{t_entry['id']}-"
            for p_file in packet_files.keys():
                if isinstance(p_file, str) and p_file.startswith(t_prefix) and _is_origin_restricted(p_file, "paper-abstract-draft", origin_restricted, abs_prefixes):
                    restricted_paths_for_bundle.add(p_file)
            res = t_entry.get("result")
            if not isinstance(res, dict):
                raise WorkspaceError(legacy_msg, "stale_decision")
            prose = res.get("prose")
            if prose is not None and (not isinstance(prose, str) or not prose.startswith("[redacted from external delivery")):
                raise WorkspaceError(legacy_msg, "stale_decision")
            for art in res.get("artifacts") or []:
                if isinstance(art, dict) and _is_origin_restricted(str(art.get("path") or ""), "paper-abstract-draft", origin_restricted, abs_prefixes):
                    raise WorkspaceError(legacy_msg, "stale_decision")
            req = t_entry.get("request")
            if isinstance(req, dict):
                for art in req.get("artifacts") or []:
                    if isinstance(art, dict) and _is_origin_restricted(str(art.get("path") or ""), "paper-abstract-draft", origin_restricted, abs_prefixes):
                        raise WorkspaceError(legacy_msg, "stale_decision")
                rd = req.get("research_draft")
                if isinstance(rd, dict) and isinstance(rd.get("source_pack"), dict) and "text" in rd["source_pack"]:
                    sp_txt = rd["source_pack"]["text"]
                    if not isinstance(sp_txt, str) or not sp_txt.startswith("[redacted from external delivery"):
                        raise WorkspaceError(legacy_msg, "stale_decision")
                rc = req.get("revision_context")
                if isinstance(rc, dict):
                    if "prose" in rc and (
                        not isinstance(rc["prose"], str) or not rc["prose"].startswith("[redacted from external delivery")
                    ):
                        raise WorkspaceError(legacy_msg, "stale_decision")
                    for art in rc.get("artifacts") or []:
                        if isinstance(art, dict) and _is_origin_restricted(str(art.get("path") or ""), "paper-abstract-draft", origin_restricted, abs_prefixes):
                            raise WorkspaceError(legacy_msg, "stale_decision")
            for att in t_entry.get("attempts") or []:
                if not isinstance(att, dict):
                    continue
                att_res = att.get("result")
                if isinstance(att_res, dict) and att_res.get("prose") is not None:
                    if not isinstance(att_res["prose"], str) or not att_res["prose"].startswith("[redacted from external delivery"):
                        raise WorkspaceError(legacy_msg, "stale_decision")
        for path in packet_files.keys():
            if path in restricted_paths_for_bundle:
                raise WorkspaceError(legacy_msg, "stale_decision")

    def decide(self, action_id, *, outcome, actor, rationale, action_hash, proof=None):
        if proof is not _LOCAL_HUMAN:
            raise WorkspaceError("Delivery requires a local human decision", "human_required")
        if outcome not in {"accept", "decline", "cancel"} or not isinstance(actor, str) or not actor.strip() or not isinstance(rationale, str) or not rationale.strip():
            raise WorkspaceError("Invalid action decision")
        with self.workspace.db(write=True) as db:
            action = self.get(action_id, db)
            pkt = action.get("packet")
            if (
                action["status"] != "awaiting_human"
                or action["action_hash"] != action_hash
                or not isinstance(pkt, dict)
                or digest(pkt) != action.get("action_hash")
            ):
                raise WorkspaceError("Action decision is stale", "stale_decision")
            if outcome == "accept":
                self._verify_current_delivery_policy(pkt, TaskService(self.workspace))
            action["decisions"].append({"gate": "local_delivery", "actor": actor, "decision": outcome, "timestamp": now(), "rationale": rationale, "affected_action_hash": action_hash})
            action["status"] = {"accept": "approved", "decline": "declined", "cancel": "cancelled"}[outcome]
            self._save(db, action)
        return action

    def _payload(self, action):
        pkt = action.get("packet")
        if not isinstance(pkt, dict) or digest(pkt) != action.get("action_hash"):
            raise WorkspaceError("Action packet digest mismatch", "stale_decision")
        tasks = TaskService(self.workspace)
        self._verify_current_delivery_policy(pkt, tasks)
        self._verify_approved_decision_binding(action)
        for task in pkt["tasks"]:
            current = tasks.get(task["id"])
            if current["action_hash"] != task["action_hash"] or current["status"] != "completed":
                raise WorkspaceError("Accepted task revision is stale", "stale_decision")
            tasks.check_inputs(current)
            try:
                tasks._check_output_artifacts(current)
            except WorkspaceError as exc:
                msg = str(exc)
                if msg.startswith("Candidate changed"):
                    raise WorkspaceError("Accepted candidate changed", "stale_candidate") from exc
                raise
        for path, sha256 in (pkt.get("restricted_local_receipts") or {}).items():
            resolved = safe_path(self.workspace.root, path, exists=True)
            if file_hash(resolved) != sha256:
                raise WorkspaceError("Restricted local source changed", "stale_candidate")
        origin_restricted, abs_prefixes = self._workspace_restricted_abstract_paths()
        include_restricted = bool(pkt.get("include_restricted_sources", False))
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_STORED) as archive:
            materials = {"delivery.json": (encoded(pkt) + "\n").encode("utf-8")}
            total = 0
            for path, sha256 in pkt["files"].items():
                if not include_restricted and _is_origin_restricted(path, None, origin_restricted, abs_prefixes):
                    raise WorkspaceError("Delivery bundle predates current source-restriction policy; prepare and approve a fresh delivery", "stale_decision")
                source = safe_path(self.workspace.root, path, exists=True)
                with source.open("rb") as source_stream:
                    raw = source_stream.read(100_000_000 - total + 1)
                total += len(raw)
                if total > 100_000_000:
                    raise WorkspaceError("Delivery exceeds 100 MB; use a narrower bundle")
                if hashlib.sha256(raw).hexdigest() != sha256:
                    raise WorkspaceError("Accepted candidate changed", "stale_candidate")
                materials["candidates/" + path] = raw
            for name, raw in sorted(materials.items()):
                archive.writestr(zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0)), raw)
        return stream.getvalue()

    def execute(self, action_id):
        action = self.get(action_id)
        if action["status"] == "completed":
            return self.reconcile(action_id)
        if action["status"] != "approved":
            raise WorkspaceError("Action is not approved or needs reconciliation; no replay", "invalid_transition")
        payload = self._payload(action)
        target = safe_path(self.workspace.root, f".research/deliveries/{action_id}.zip")
        expected = hashlib.sha256(payload).hexdigest()
        with self.workspace.db(write=True) as db:
            current = self.get(action_id, db)
            if current["status"] != "approved":
                raise WorkspaceError("Another executor claimed this action", "conflict")
            current_pkt = current.get("packet")
            if not isinstance(current_pkt, dict) or digest(current_pkt) != current.get("action_hash"):
                raise WorkspaceError("Action packet digest mismatch", "stale_decision")
            self._verify_approved_decision_binding(current)
            current.update(status="pending_external_action", expected_sha256=expected, output_path=target.relative_to(self.workspace.root).as_posix())
            self._save(db, current)
        # Exclusive creation prevents overwrite; a crash leaves pending state.
        target.parent.mkdir(parents=True, exist_ok=True)
        import os
        with target.open("xb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        return self.reconcile(action_id)

    def reconcile(self, action_id):
        with self.workspace.db(write=True) as db:
            action = self.get(action_id, db)
            if action["status"] not in {"pending_external_action", "completed"}:
                raise WorkspaceError("No dispatched action to reconcile", "invalid_transition")
            target = safe_path(self.workspace.root, action["output_path"])
            if not target.is_file() or file_hash(target) != action["expected_sha256"]:
                raise WorkspaceError("Delivery outcome is incomplete or changed; preserve files and investigate. No replay.", "reconcile_required")
            action["status"] = "completed"
            if action["receipt"] is None:
                action["receipt"] = {"path": action["output_path"], "sha256": action["expected_sha256"], "verified_at": now()}
            self._save(db, action)
        return action
