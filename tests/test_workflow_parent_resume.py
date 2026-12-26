"""Offline checks for the public goal envelope and state-only workflow recovery."""
import json
from pathlib import Path

import pytest

from research_hub import workflow_runtime as runtime
from research_hub.cli_entry import main


def test_skill_describes_only_supported_acceptance_methods():
    root = Path(__file__).resolve().parents[1]
    skill = Path("research-workflow-orchestrator/SKILL.md")
    text = (root / "skills" / skill).read_text(encoding="utf-8")
    assert "APPROVE <action_hash_prefix>" not in text
    assert "accept <exact-action-hash>" in text
    assert text == (root / "src/research_hub/skills_data" / skill).read_text(encoding="utf-8")


@pytest.fixture
def governed(tmp_path, monkeypatch, request):
    goals = pytest.importorskip("agent_collab_harness.goals")
    base = {
        "schema_version": 1, "policy_id": "offline-check",
        "human_authorization": {"key_hashes": {}},
        "limits": {
            "max_cycles": 3, "max_tool_calls": 10, "max_elapsed_seconds": 60,
            "checkpoint_transcript_bytes": 100, "max_transcript_bytes": 200,
            "max_same_failure_retries": 2, "max_no_evidence_cycles": 2,
            "max_children_per_parent": 4, "max_concurrency": 4,
            "max_task_packet_tokens": 500, "max_parent_summary_tokens": 100,
            "max_memory_digest_tokens": 100, "max_child_result_words": 50,
        },
    }
    task = {
        "schema_version": 1, "task_id": "local", "parent_id": None, "status": "running",
        "cycle": 0, "tool_calls": 0, "elapsed_seconds": 0, "transcript_bytes": 0,
        "same_failure_retries": 0, "no_evidence_cycles": 0,
        "active_children": 0, "children_spawned": 3,
        "last_checkpoint_transcript_bytes": 0, "task_packet_tokens": 0,
        "parent_summary_tokens": 0, "memory_digest_tokens": 0, "child_result_words": 0,
        "evidence_refs": [], "decisions": [], "overrides": [], "stop_reason": None,
        "updated_at": "2026-01-01T00:00:00Z",
    }
    count, active, kind = getattr(request, "param", (3, 0, "execute"))
    task["active_children"] = active
    if count is None:
        del task["children_spawned"]
    else:
        task["children_spawned"] = count
    goal = goals.new_goal(task, goal_id="local", next_step="Inspect state")
    goal["action_kind"] = kind
    goal["review_required"] = True
    policy = tmp_path / "policy.json"
    checkpoint = tmp_path / "checkpoint.json"
    if kind == "v1":
        goal = task
    policy.write_text(json.dumps(base if kind == "v1" else goals.goal_policy(base)), encoding="utf-8")
    checkpoint.write_text(json.dumps(goal), encoding="utf-8")
    monkeypatch.delenv(runtime.HUMAN_KEYS_ENV, raising=False)
    monkeypatch.setenv(runtime.POLICY_ENV, str(policy))
    result = runtime.initialize_workflow(tmp_path, checkpoint_ref=checkpoint)
    return Path(result["state_path"]), checkpoint


def test_verified_v2_task_uses_nested_decisions_without_granting_approval(governed):
    path, _ = governed
    decision, envelope, reserve = runtime._evaluate_configured_policy_and_checkpoint(runtime.load_state(path))
    assert reserve == 1
    assert decision["decision"] == "continue"
    assert "decisions" not in envelope
    assert runtime._checkpoint_task(envelope) is envelope["task"]
    assert runtime._checkpoint_task(envelope["task"]) is envelope["task"]
    assert not envelope["task"]["decisions"]


def test_reserved_review_allows_only_explicit_parent_resume(governed, capsys):
    path, checkpoint = governed
    before = checkpoint.read_bytes()
    args = ["workflow", "resume", "--state", str(path), "--json"]
    assert main(args) == 1
    blocked = json.loads(capsys.readouterr().out)
    assert blocked["policy_decision"]["decision"] == "continue"
    assert blocked["policy_decision"]["spawn_allowed"] is False
    assert main([*args, "--parent-only"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["resumed"] and resumed["state"]["status"] == "running"
    assert resumed["policy_decision"]["spawn_allowed"] is False
    assert checkpoint.read_bytes() == before
    from types import SimpleNamespace
    from research_hub.workspace.executor import check_policy, WorkspaceError
    workspace = SimpleNamespace(root=path.parent.parent, project_dir=lambda _: path.parent)
    with pytest.raises(WorkspaceError, match="does not authorize executor start"):
        check_policy(workspace, "local")
    assert runtime._evaluate_configured_policy(runtime.load_state(path))["spawn_allowed"] is False


@pytest.mark.parametrize("block", [
    "wait", "active", "compaction", "human", "gate", "missing", "external",
    "retry", "cancelled", "changed-policy", "malformed",
])
def test_parent_resume_fails_closed(governed, block):
    path, checkpoint = governed
    goal = json.loads(checkpoint.read_bytes())
    if block == "wait":
        goal["action_kind"] = "wait"
    elif block == "active":
        goal["task"]["active_children"] = 1
    elif block == "compaction":
        goal["task"]["child_result_words"] = 50
    elif block == "human":
        goal["requires_human"] = True
    elif block == "retry":
        goal["task"]["same_failure_retries"] = 2
    elif block == "cancelled":
        goal["task"]["status"] = "cancelled"
    elif block == "external":
        runtime.prepare_external_action(path, {"action_id": "local", "payload": {"value": "draft"}})
    elif block == "changed-policy":
        policy = checkpoint.with_name("policy.json")
        data = json.loads(policy.read_bytes())
        data["reviewer_reserve"] = 2
        policy.write_text(json.dumps(data), encoding="utf-8")
        with pytest.raises(runtime.WorkflowContractError, match="policy hash differs"):
            runtime.resume_workflow(path, parent_only=True)
        return
    elif block == "malformed":
        checkpoint.write_text("{", encoding="utf-8")
        with pytest.raises(runtime.WorkflowContractError, match="failed closed"):
            runtime.resume_workflow(path, parent_only=True)
        return
    elif block == "gate":
        runtime.prepare_gated_action(path, {
            "action_id": "preview", "tool": "offline", "mode": "preview",
            "scope": [".research/"], "input_hashes": [], "parameters_hash": "a" * 64,
            "validation_contract": "manual",
        }, gate="scope_commitment")
    else:
        checkpoint.unlink()
        with pytest.raises(runtime.WorkflowContractError, match="failed closed"):
            runtime.resume_workflow(path, parent_only=True)
        return
    checkpoint.write_text(json.dumps(goal), encoding="utf-8")
    result = runtime.resume_workflow(path, parent_only=True)
    assert result["ok"] is False
    state = runtime.load_state(path)
    assert not state["decisions"]
    if block == "external":
        assert state["pending_external_action"]["action_id"] == "local"
    if block == "gate":
        assert state["pending_action"]["gate"] == "scope_commitment"


def test_v2_gate_without_trusted_decision_stays_pending(governed, capsys):
    path, checkpoint = governed
    prepared = runtime.prepare_gated_action(path, {
        "action_id": "review", "tool": "offline", "mode": "preview",
        "scope": [".research/"], "input_hashes": [], "parameters_hash": "b" * 64,
        "validation_contract": "manual",
    }, gate="scope_commitment")
    before = path.read_bytes()
    args = ["workflow", "decide", "--state", str(path), "--outcome", "accept",
            "--actor", "human:unverified", "--rationale", "untrusted",
            "--action-hash", prepared["action_hash"], "--json"]
    assert main(args) == 1
    assert "verified policy checkpoint" in json.loads(capsys.readouterr().out)["error"]
    goal = json.loads(checkpoint.read_bytes())
    goal["task"]["decisions"] = ["invalid-record"]
    checkpoint.write_text(json.dumps(goal), encoding="utf-8")
    assert main(args) == 1
    assert "failed closed" in json.loads(capsys.readouterr().out)["error"]
    assert path.read_bytes() == before


def test_reserved_resume_does_not_replace_existing_gate_or_blocker(governed):
    path, _ = governed
    runtime.prepare_gated_action(path, {
        "action_id": "review", "tool": "offline", "mode": "preview",
        "scope": [".research/"], "input_hashes": [], "parameters_hash": "b" * 64,
        "validation_contract": "manual",
    }, gate="scope_commitment")
    before = path.read_bytes()
    assert runtime.resume_workflow(path, parent_only=True)["ok"] is False
    assert path.read_bytes() == before


def _with_history(path, **changes):
    state = runtime.load_state(path)
    state.update(changes)
    state["external_write_ledger"] = [
        {"action_hash": "a" * 64, "result_ref": "fixture", "completed_at": state["updated_at"]}
    ]
    state["evidence_packet_refs"] = ["fixture"]
    runtime._require_valid(state, state_path=path)
    runtime._atomic_write_yaml(path, state)
    # Reserializing even the same values would lose this comment.
    with path.open("ab") as stream:
        stream.write(b"\n# preserve original bytes\n")


@pytest.mark.parametrize("ordinary_first", [False, True])
@pytest.mark.parametrize("hold", [
    "independent", "generic", "reconcile_required", "pending_external_action",
    "blocked", "running_with_blocker", "gate", "external",
])
@pytest.mark.parametrize("governed", [(3, 0, "execute"), (0, 0, "execute")], indirect=True)
def test_protected_resume_preserves_state(governed, hold, ordinary_first, capsys):
    path, checkpoint = governed
    changes = {}
    if hold in {"independent", "generic"}:
        reason = "Awaiting independent review" if hold == "independent" else "Agent policy did not authorize resume: "
        changes.update(status="blocked", recovery_status="blocked", blocker=reason)
    elif hold == "running_with_blocker":
        changes.update(blocker="Awaiting independent review")
    elif hold == "gate":
        runtime.prepare_gated_action(path, {
            "action_id": "review", "tool": "offline", "mode": "preview",
            "scope": [".research/"], "input_hashes": [], "parameters_hash": "b" * 64,
            "validation_contract": "manual",
        }, gate="scope_commitment")
    elif hold == "external":
        runtime.prepare_external_action(path, {"action_id": "local", "payload": {"value": "draft"}})
    else:
        changes.update(recovery_status=hold)
    _with_history(path, **changes)
    before = path.read_bytes(), checkpoint.read_bytes()
    args = ["workflow", "resume", "--state", str(path), "--json"]
    for extra in ([[], ["--parent-only"]] if ordinary_first else [["--parent-only"]]):
        assert main([*args, *extra]) == 1
        assert json.loads(capsys.readouterr().out)["resumed"] is False
        assert (path.read_bytes(), checkpoint.read_bytes()) == before


@pytest.mark.parametrize("governed", [
    (None, 0, "execute"), (0, 0, "execute"), (3, 0, "execute"),
], indirect=True)
@pytest.mark.parametrize("recovery", ["clean", "recovered"])
def test_idle_parent_is_read_only(governed, recovery, capsys):
    path, checkpoint = governed
    _with_history(path, recovery_status=recovery)
    before = path.read_bytes(), checkpoint.read_bytes()
    args = ["workflow", "resume", "--state", str(path), "--json"]
    reserved = json.loads(before[1])["task"].get("children_spawned", 0) == 3
    if reserved:
        assert main(args) == 1
        assert json.loads(capsys.readouterr().out)["policy_decision"]["spawn_allowed"] is False
        assert (path.read_bytes(), checkpoint.read_bytes()) == before
    assert main([*args, "--parent-only"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["resumed"] and result["state"] == runtime.load_state(path)
    assert result["policy_decision"]["spawn_allowed"] is (not reserved)
    assert (path.read_bytes(), checkpoint.read_bytes()) == before


@pytest.mark.parametrize("governed", [
    (1, 1, "execute"), (3, 0, "review"), (0, 0, "diagnose"), (4, 0, "execute"),
], indirect=True)
def test_parent_only_never_falls_through_to_normal_resume(governed):
    path, checkpoint = governed
    before = path.read_bytes(), checkpoint.read_bytes()
    assert not runtime.resume_workflow(path, parent_only=True)["ok"]
    assert (path.read_bytes(), checkpoint.read_bytes()) == before


@pytest.mark.parametrize("governed", [(3, 0, "review")], indirect=True)
def test_generic_executor_cannot_consume_review_capacity(governed):
    from types import SimpleNamespace
    from research_hub.workspace.executor import check_policy, WorkspaceError
    path, _ = governed
    assert runtime._evaluate_configured_policy(runtime.load_state(path))["spawn_allowed"]
    workspace = SimpleNamespace(root=path.parent.parent, project_dir=lambda _: path.parent)
    with pytest.raises(WorkspaceError, match="does not authorize executor start"):
        check_policy(workspace, "local")


def test_parent_only_requires_configured_v2(tmp_path):
    path = Path(runtime.initialize_workflow(tmp_path)["state_path"])
    before = path.read_bytes()
    assert not runtime.resume_workflow(path, parent_only=True)["ok"]
    assert path.read_bytes() == before
    assert runtime.resume_workflow(path)["ok"]


@pytest.mark.parametrize("governed", [(0, 0, "v1")], indirect=True)
def test_ordinary_v1_still_works_but_parent_only_requires_v2(governed):
    path, checkpoint = governed
    before = path.read_bytes(), checkpoint.read_bytes()
    assert not runtime.resume_workflow(path, parent_only=True)["ok"]
    assert (path.read_bytes(), checkpoint.read_bytes()) == before
    assert runtime.resume_workflow(path)["ok"]


def test_unresolved_history_is_not_clean(governed):
    path, checkpoint = governed
    _with_history(path, attempt_history=[{
        "action_hash": "c" * 64, "attempt": 1, "status": "blocked",
        "recorded_at": runtime.load_state(path)["updated_at"],
        "evidence_refs": ["unresolved_external_action:fixture"],
    }])
    before = path.read_bytes(), checkpoint.read_bytes()
    assert not runtime.resume_workflow(path, parent_only=True)["ok"]
    assert not runtime.resume_workflow(path)["ok"]
    assert (path.read_bytes(), checkpoint.read_bytes()) == before


@pytest.mark.parametrize("recorded", [False, True])
def test_optional_history_evidence_requires_matching_ledger(governed, recorded):
    path, checkpoint = governed
    _with_history(path, attempt_history=[{
        "action_hash": ("a" if recorded else "c") * 64, "attempt": 1, "status": "blocked",
        "recorded_at": runtime.load_state(path)["updated_at"],
    }])
    before = path.read_bytes(), checkpoint.read_bytes()
    assert runtime.resume_workflow(path, parent_only=True)["ok"] is recorded
    assert (path.read_bytes(), checkpoint.read_bytes()) == before


@pytest.mark.parametrize("other_hold", [
    None, "Awaiting independent review", "External action outcome is unknown; reconcile it before retrying.",
])
def test_standalone_external_result_resolves_only_its_bound_hold(tmp_path, other_hold):
    path = Path(runtime.initialize_workflow(tmp_path)["state_path"])
    digest = runtime.prepare_external_action(path, {"action_id": "fixture"})["action_hash"]
    assert runtime.resume_workflow(path)["reason"] == "reconcile_required"
    if other_hold:
        _with_history(path, blocker=other_hold)
    before = path.read_bytes()
    with pytest.raises(runtime.WorkflowContractError, match="does not match"):
        runtime.record_external_result(path, action_hash="f" * 64, result_ref="fixture")
    assert path.read_bytes() == before
    runtime.record_external_result(path, action_hash=digest, result_ref="fixture")
    saved = path.read_bytes()
    assert runtime.resume_workflow(path)["ok"] is (other_hold is None)
    state = runtime.load_state(path)
    assert state["blocker"] == other_hold
    assert state["external_write_ledger"][-1]["action_hash"] == digest
    if other_hold:
        assert saved == path.read_bytes()


@pytest.mark.parametrize("governed", [(4, 0, "execute")], indirect=True)
@pytest.mark.parametrize("hold", [
    None, "independent", "legacy", "reconcile_required", "gate", "external", "cancelled", "retry",
])
@pytest.mark.parametrize("late_evidence", [False, True])
def test_resume_across_linked_slice_advance(governed, hold, late_evidence, capsys):
    from types import SimpleNamespace
    from agent_collab_harness import goals
    from research_hub.workspace.executor import check_policy, WorkspaceError

    path, checkpoint = governed
    workspace = SimpleNamespace(root=path.parent.parent, project_dir=lambda _: path.parent)
    goal = json.loads(checkpoint.read_bytes())
    if not late_evidence:
        goal["task"]["evidence_refs"] = ["synthetic-fixture"]
        checkpoint.write_text(json.dumps(goal), encoding="utf-8")
    policy = json.loads(checkpoint.with_name("policy.json").read_bytes())
    blockers = {
        "independent": "Awaiting independent review",
        "legacy": "Agent policy did not authorize resume: slice_limit:children_spawned",
        "retry": "Retry bound exhausted for the pending action.",
    }
    changes = {}
    if hold in blockers:
        changes.update(status="blocked", recovery_status="blocked", blocker=blockers[hold])
    elif hold == "reconcile_required":
        changes.update(recovery_status=hold)
    elif hold in {"gate", "cancelled"}:
        pending = runtime.prepare_gated_action(path, {
            "action_id": "review", "tool": "offline", "mode": "preview",
            "scope": [".research/"], "input_hashes": [], "parameters_hash": "b" * 64,
            "validation_contract": "manual",
        }, gate="scope_commitment")
        if hold == "cancelled":
            runtime.decide_workflow(
                path, outcome="cancel", actor="human:fixture", rationale="synthetic stop",
                action_hash=pending["action_hash"],
            )
    elif hold == "external":
        runtime.prepare_external_action(path, {"action_id": "local", "payload": {"value": "draft"}})
    _with_history(path, **changes)
    before = path.read_bytes()
    original = runtime.load_state(path)
    decision = runtime._evaluate_configured_policy(original)
    assert decision["decision"] == "checkpoint" and decision["scope"] == "slice"
    assert decision["auto_continue"] is (not late_evidence)
    assert decision["checkpoint_required"] is True and decision["spawn_allowed"] is False
    args = ["workflow", "resume", "--state", str(path), "--json"]
    prior = checkpoint.read_bytes()
    for extra in ([], ["--parent-only"], []):
        assert main([*args, *extra]) == 1
        refused = json.loads(capsys.readouterr().out)
        assert refused["resumed"] is False
        if hold is None:
            assert refused["policy_decision"] == decision
        with pytest.raises(WorkspaceError):
            check_policy(workspace, "local")
        assert checkpoint.read_bytes() == prior
    after_refusal = path.read_bytes()

    if late_evidence:
        from agent_collab_harness.errors import HarnessValidationError

        with pytest.raises(HarnessValidationError, match="advance not authorized"):
            goals.advance_checkpoint(goal, policy, request_id="premature")
        goal["task"]["evidence_refs"] = ["synthetic-fixture"]
        checkpoint.write_text(json.dumps(goal), encoding="utf-8")
        # Evidence permits the transition, never an executor start before it.
        ready = runtime.resume_workflow(path)
        assert not ready["ok"]
        if hold is None:
            assert ready["policy_decision"]["auto_continue"] is True
        with pytest.raises(WorkspaceError):
            check_policy(workspace, "local")
    advanced = goals.advance_checkpoint(goal, policy, request_id="synthetic-advance")
    assert advanced["slice_id"] == 1 and advanced["totals"] == goal["totals"]
    assert advanced["history"][0]["task_sha256"] == goals.canonical_sha256(goal["task"])
    assert advanced["review_required"] and not advanced["task"]["decisions"]
    checkpoint.write_text(json.dumps(advanced), encoding="utf-8")
    linked = checkpoint.read_bytes()
    fresh = runtime._evaluate_configured_policy(runtime.load_state(path))
    assert fresh["decision"] == "continue" and fresh["spawn_allowed"] is True
    assert fresh["checkpoint_required"] is False
    expected = 0 if hold is None else 1
    assert main(args) == expected
    result = json.loads(capsys.readouterr().out)
    assert result["resumed"] is (hold is None)
    assert after_refusal == before
    if hold is None:
        assert check_policy(workspace, "local") == fresh
        assert result["state"]["status"] == "running"
        for key in ("external_write_ledger", "evidence_packet_refs", "decisions", "attempt_history"):
            assert result["state"][key] == original[key]
    else:
        with pytest.raises(WorkspaceError):
            check_policy(workspace, "local")
        assert path.read_bytes() == before
    saved = path.read_bytes()
    assert main([*args, "--parent-only"]) == expected
    assert json.loads(capsys.readouterr().out)["resumed"] is (hold is None)
    assert (path.read_bytes(), checkpoint.read_bytes()) == (saved, linked)


@pytest.mark.parametrize("governed", [(4, 0, "execute")], indirect=True)
@pytest.mark.parametrize("block", ["retry", "human"])
def test_policy_stop_still_blocks(governed, block):
    path, checkpoint = governed
    goal = json.loads(checkpoint.read_bytes())
    goal["task"]["evidence_refs"] = ["synthetic-fixture"]
    if block == "retry":
        goal["task"]["same_failure_retries"] = 2
    if block == "human":
        goal["requires_human"] = True
    checkpoint.write_text(json.dumps(goal), encoding="utf-8")
    before = checkpoint.read_bytes()
    result = runtime.resume_workflow(path)
    assert not result["ok"] and result["policy_decision"]["auto_continue"] is False
    assert result["policy_decision"]["decision"] == "stop"
    assert runtime.load_state(path)["status"] == "blocked"
    saved = path.read_bytes()
    assert not runtime.resume_workflow(path, parent_only=True)["ok"]
    assert not runtime.resume_workflow(path)["ok"]
    assert (path.read_bytes(), checkpoint.read_bytes()) == (saved, before)


@pytest.mark.parametrize("governed", [(0, 0, "v1"), (0, 0, "execute")], indirect=True)
@pytest.mark.parametrize("held", [False, True])
def test_retry_after_transcript_checkpoint(governed, held):
    from types import SimpleNamespace
    from research_hub.workspace.executor import check_policy, WorkspaceError

    path, checkpoint = governed
    workspace = SimpleNamespace(root=path.parent.parent, project_dir=lambda _: path.parent)
    envelope = json.loads(checkpoint.read_bytes())
    task = envelope.get("task", envelope)
    task["transcript_bytes"] = 100
    checkpoint.write_text(json.dumps(envelope), encoding="utf-8")
    _with_history(path, blocker="Awaiting independent review" if held else None)
    before = path.read_bytes(), checkpoint.read_bytes()
    for parent_only in (False, True, False):
        result = runtime.resume_workflow(path, parent_only=parent_only)
        assert not result["ok"] and result["policy_decision"]["decision"] == "checkpoint"
        assert result["policy_decision"]["checkpoint_required"] is True
        with pytest.raises(WorkspaceError):
            check_policy(workspace, "local")
        assert checkpoint.read_bytes() == before[1]
    refused = path.read_bytes()

    task["last_checkpoint_transcript_bytes"] = task["transcript_bytes"]
    checkpoint.write_text(json.dumps(envelope), encoding="utf-8")
    updated = checkpoint.read_bytes()
    fresh = runtime._evaluate_configured_policy(runtime.load_state(path))
    assert fresh["decision"] == "continue" and fresh["spawn_allowed"] is True
    assert runtime.resume_workflow(path)["ok"] is (not held)
    assert refused == before[0] and checkpoint.read_bytes() == updated
    if held:
        assert not runtime.resume_workflow(path, parent_only=True)["ok"]
        with pytest.raises(WorkspaceError):
            check_policy(workspace, "local")
        assert path.read_bytes() == before[0]
    else:
        assert check_policy(workspace, "local") == fresh


@pytest.mark.parametrize("version", [1, 2])
def test_checkpoint_refusal_is_transient_without_optional_engine(tmp_path, monkeypatch, version):
    path = Path(runtime.initialize_workflow(tmp_path)["state_path"])
    before = path.read_bytes()
    decision = dict(schema_version=version, decision="checkpoint", checkpoint_required=True,
                    spawn_allowed=False, reasons=["checkpoint_required:test"])
    if version == 2:
        decision.update(scope="slice", auto_continue=False)
    monkeypatch.setattr(runtime, "_evaluate_configured_policy", lambda _: decision)
    assert runtime.resume_workflow(path)["reason"] == "policy_blocked"
    assert path.read_bytes() == before
