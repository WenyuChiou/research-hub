"""Contract tests for the human-in-the-loop research workflow skill."""

from __future__ import annotations

import copy
import json
import re
import shlex
from pathlib import Path
from string import Template

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "research-workflow-orchestrator"
MIRROR = (
    ROOT
    / "src"
    / "research_hub"
    / "skills_data"
    / "research-workflow-orchestrator"
)

EXPECTED_STAGES = [
    "orient",
    "scope",
    "discover",
    "synthesize",
    "design",
    "execute",
    "write",
    "release",
]
REQUIRED_GATES = {
    "scope_commitment",
    "external_write",
    "experiment_authorization",
    "semantic_revision",
    "release_authorization",
}


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _schema() -> dict:
    return _load_json(SKILL / "references" / "workflow-state.schema.json")


def _fixture() -> dict:
    return yaml.safe_load(
        (ROOT / "tests" / "fixtures" / "research_workflow_state_valid.yml").read_text(
            encoding="utf-8"
        )
    )


def _validator() -> Draft202012Validator:
    return Draft202012Validator(_schema(), format_checker=FormatChecker())


def test_skill_ships_complete_progressive_disclosure_bundle():
    expected = {
        Path("SKILL.md"),
        Path("evals/evals.json"),
        Path("references/tool-adapters.md"),
        Path("references/evidence-agent-harness.md"),
        Path("references/workflow-contract.md"),
        Path("references/workflow-state.schema.json"),
    }
    actual = {p.relative_to(SKILL) for p in SKILL.rglob("*") if p.is_file()}
    assert expected <= actual


def test_workflow_contract_defines_stages_and_human_gates():
    contract = (SKILL / "references" / "workflow-contract.md").read_text(
        encoding="utf-8"
    )
    for stage in EXPECTED_STAGES:
        assert f"`{stage}`" in contract
    for gate in REQUIRED_GATES:
        assert f"`{gate}`" in contract
    for decision in ("accept", "decline", "cancel"):
        assert f"`{decision}`" in contract
    assert "Never collect secrets" in contract
    assert "bounded" in contract.lower()


def test_state_schema_has_resumable_decisions_and_artifact_provenance():
    schema = _schema()
    Draft202012Validator.check_schema(schema)
    assert schema["$schema"].startswith("https://json-schema.org/")
    required = set(schema["required"])
    assert {
        "schema_version",
        "workflow_id",
        "current_stage",
        "status",
        "actions",
        "decisions",
        "artifacts",
        "pending_action",
    } <= required

    stage_enum = schema["$defs"]["stage"]["enum"]
    assert stage_enum == EXPECTED_STAGES
    decision_enum = schema["$defs"]["decision"]["properties"]["outcome"]["enum"]
    assert decision_enum == ["accept", "decline", "revise", "cancel"]
    assert "cancelled" in schema["properties"]["status"]["enum"]
    decision_required = set(schema["$defs"]["decision"]["required"])
    assert {"action_id", "action_hash", "scope", "parameters_hash", "resource_bounds", "authorization_source"} <= decision_required
    action_required = set(schema["$defs"]["action"]["required"])
    assert {"action_id", "action_hash", "attempts", "validation_contract", "input_hashes"} <= action_required
    artifact_required = set(schema["$defs"]["artifact"]["required"])
    assert {"path", "stage", "sha256", "created_at"} <= artifact_required


def test_example_state_validates_against_shipped_schema():
    errors = list(_validator().iter_errors(_fixture()))
    assert not errors, "\n".join(error.message for error in errors)


def test_unscoped_approval_and_secret_field_fail_closed():
    state = _fixture()
    del state["decisions"][0]["action_id"]
    assert list(_validator().iter_errors(state))

    state = _fixture()
    state["pending_action"]["api_key"] = "must-never-be-stored"
    assert list(_validator().iter_errors(state))


def test_malformed_action_envelope_is_rejected():
    state = _fixture()
    state["actions"][0]["attempts"] = [
        {
            "number": 1,
            "started_at": "2026-08-30T14:00:00Z",
            "finished_at": "2026-08-30T14:01:00Z",
            "status": "success",
            "outputs": [],
        }
    ]
    assert list(_validator().iter_errors(state))


def test_cancelled_is_clean_terminal_state_with_scoped_cancel_decision():
    state = _fixture()
    state["status"] = "cancelled"
    state["pending_action"] = None
    state["blocker"] = None
    cancel = copy.deepcopy(state["decisions"][0])
    cancel.update({"action_id": "cancel-workflow", "outcome": "cancel", "rationale": "Researcher ended the workflow."})
    state["decisions"].append(cancel)
    assert not list(_validator().iter_errors(state))

    state["decisions"].pop()
    assert list(_validator().iter_errors(state))


def test_waiting_for_human_requires_a_gated_pending_action():
    state = _fixture()
    state["status"] = "waiting_for_human"
    state["pending_action"]["gate"] = None
    assert list(_validator().iter_errors(state))


def test_completed_requires_release_stage_and_accepted_release_gate():
    state = _fixture()
    state["status"] = "completed"
    state["pending_action"] = None
    state["blocker"] = None
    assert list(_validator().iter_errors(state))

    release = copy.deepcopy(state["decisions"][0])
    release.update({"action_id": "release-project", "gate": "release_authorization", "outcome": "decline"})
    state["current_stage"] = "release"
    state["decisions"].append(release)
    assert list(_validator().iter_errors(state))

    state["decisions"][-1]["outcome"] = "accept"
    assert not list(_validator().iter_errors(state))


def test_blocked_requires_nonempty_recovery_condition():
    state = _fixture()
    state["status"] = "blocked"
    state.pop("blocker", None)
    assert list(_validator().iter_errors(state))
    state["blocker"] = ""
    assert list(_validator().iter_errors(state))
    state["blocker"] = "Install the missing scholarly API adapter and resume."
    assert not list(_validator().iter_errors(state))


def test_tool_adapters_cover_each_stage_and_capability_fallback():
    adapters = (SKILL / "references" / "tool-adapters.md").read_text(
        encoding="utf-8"
    )
    for stage in EXPECTED_STAGES:
        assert f"| `{stage}` |" in adapters
    assert "capability negotiation" in adapters.lower()
    assert "elicitation" in adapters.lower()
    assert "chat/CLI fallback" in adapters
    assert "Never put credentials" in adapters
    row = next(line for line in adapters.splitlines() if line.startswith("| Human decision |"))
    assert "acceptance lacks exact-action authorization" in row


def test_fallback_prompts_keep_acceptance_gated():
    for filename, heading in (
        ("tool-adapters.md", "MCP interaction contract"),
        ("workflow-contract.md", "Degraded operation"),
    ):
        text = (SKILL / "references" / filename).read_text(encoding="utf-8")
        section = text.split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]
        guidance = " ".join(section.split())
        assert "Chat and MCP prompts collect the choice" in guidance
        assert "For `accept`, keep the gate pending" in guidance
        assert "verified signed policy checkpoint for this gate and exact action hash" in guidance
        assert "research-hub workflow decide --interactive " in guidance
        assert "types `accept <exact-action-hash>` at a local TTY" in guidance
        for outcome in ("decline", "revise", "cancel"):
            assert f"`{outcome}`" in guidance


@pytest.mark.parametrize(
    "path",
    [
        SKILL / "SKILL.md",
        SKILL / "references" / "tool-adapters.md",
        SKILL / "references" / "workflow-contract.md",
        ROOT / "docs" / "workflow-runtime.md",
    ],
    ids=["skill", "adapters", "contract", "runtime"],
)
def test_interactive_accept_example_parses(path):
    from research_hub.cli import build_parser

    text = path.read_text(encoding="utf-8")
    guidance = " ".join(text.split())
    assert "stable researcher ID" in guidance and "`lee-42`" in guidance
    assert "1 to 194 characters with no whitespace" in guidance
    assert "Omit the `human:` prefix" in guidance
    assert "nonempty rationale of up to 2000 characters" in guidance
    assert "1 to 1000 characters with PowerShell `Read-Host`" in guidance
    values = {
        "state": "Trial & QA (2)/.research/workflow_state.yml",
        "researcherId": "lee-42",
        "reason": "Reviewed $20 estimate & O'Neil's notes",
        "actionHash": "ab" * 32,
    }
    parser = build_parser()
    for shell in ("bash", "powershell"):
        blocks = re.findall(rf"```{shell}\n(.*?)\n```", text, re.DOTALL)
        block, = [b for b in blocks if "workflow decide" in b]
        command, = [s.strip() for s in block.splitlines() if "workflow decide" in s]
        assert command.startswith("research-hub workflow decide ")
        assert "Researcher ID (no whitespace or prefix)" in block
        limit = 2000 if shell == "bash" else 1000
        assert f"Rationale (1-{limit} characters)" in block
        for key in values:
            if shell == "bash":
                assert re.search(rf"IFS= read -r -p '[^']+' {key} &&", block)
            else:
                assert f"${key} = Read-Host " in block
            prefix = "human:" if key == "researcherId" else ""
            assert f'"{prefix}${key}"' in command

        # Bind values after tokenization. Never execute Markdown or dispatch a decision.
        argv = [Template(token).substitute(values) for token in shlex.split(command)[1:]]
        args = parser.parse_args(argv)
        assert args.workflow_command == "decide" and args.interactive
        assert args.state == values["state"] and args.outcome == "accept"
        assert args.actor == "human:" + values["researcherId"]
        assert args.rationale == values["reason"]
        assert args.action_hash == values["actionHash"]
        state = _fixture()
        state["decisions"][0].update(decided_by=args.actor, rationale=args.rationale)
        _validator().validate(state)


@pytest.mark.parametrize(
    "field,value,valid",
    [
        ("decided_by", "human:x", True),
        ("decided_by", "human:" + "x" * 194, True),
        ("decided_by", "human:" + "x" * 195, False),
        ("decided_by", "human:", False),
        ("decided_by", "human:Lee O'Neil", False),
        ("decided_by", "human:lee\t42", False),
        ("rationale", "", False),
        ("rationale", "x", True),
        ("rationale", "x" * 2000, True),
        ("rationale", "x" * 2001, False),
    ],
    ids=["short-id", "max-id", "long-id", "empty-id", "display-name", "tab",
         "empty-reason", "short-reason", "max-reason", "long-reason"],
)
def test_decision_input_limits(field, value, valid):
    state = _fixture()
    state["decisions"][0][field] = value
    errors = list(_validator().iter_errors(state))
    assert [list(error.path) for error in errors] == ([] if valid else [["decisions", 0, field]])


def test_skill_and_installer_mirror_are_byte_identical():
    source_files = {p.relative_to(SKILL) for p in SKILL.rglob("*") if p.is_file()}
    mirror_files = {p.relative_to(MIRROR) for p in MIRROR.rglob("*") if p.is_file()}
    assert source_files == mirror_files
    for rel in source_files:
        assert (SKILL / rel).read_bytes() == (MIRROR / rel).read_bytes()
