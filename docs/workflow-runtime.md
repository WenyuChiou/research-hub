# Deterministic workflow runtime

The workflow runtime is the durable control layer for the eight-stage research
lifecycle. It records decisions and recovery state; it does not silently execute
Zotero, NotebookLM, GitHub, or other external writes.

## CLI

```text
research-hub workflow init --project-root . --json
research-hub workflow status --state .research/workflow_state.yml --json
research-hub workflow validate --state .research/workflow_state.yml --json
research-hub workflow resume --state .research/workflow_state.yml --json
research-hub workflow migrate --state .research/workflow_state.yml --json
research-hub workflow migrate --state .research/workflow_state.yml --apply --json
```

Migration is dry-run by default. Apply creates a byte-for-byte backup, validates
the 1.1 candidate, and atomically replaces the original.

### Interactive acceptance

Review the pending action before accepting it. At the final local TTY prompt,
the researcher must type `accept <exact-action-hash>` with that same full hash.

Run one block unchanged at the project root. Enter values at the prompts,
without shell quoting. Use the reviewed state file (normally
`.research/workflow_state.yml`) and its full `pending_action.action_hash`
(64 lowercase hexadecimal characters).

Enter your stable researcher ID (for example, `lee-42`). Use 1 to 194 characters
with no whitespace. Omit the `human:` prefix because the command adds it.
Do not enter a display name. The schema requires a nonempty rationale of up
to 2000 characters. In either shell, keep the rationale concise to avoid
terminal truncation. Use one line of 1 to 200 characters. For more detail,
refer to the decision or evidence record.

**Bash**

```bash
IFS= read -r -p 'State path: ' state &&
IFS= read -r -p 'Researcher ID (no whitespace or prefix): ' researcherId &&
IFS= read -r -p 'Rationale (one line, 1-200 characters): ' reason &&
IFS= read -r -p 'Full action hash: ' actionHash &&
research-hub workflow decide --interactive --state="$state" --outcome accept --actor="human:$researcherId" --rationale="$reason" --action-hash="$actionHash" --json
```

**PowerShell 7.3+**

```powershell
& {
    $state = Read-Host 'State path'
    $researcherId = Read-Host 'Researcher ID (no whitespace or prefix)'
    $reason = Read-Host 'Rationale (one line, 1-200 characters)'
    $actionHash = Read-Host 'Full action hash'
    research-hub workflow decide --interactive --state="$state" --outcome accept --actor="human:$researcherId" --rationale="$reason" --action-hash="$actionHash" --json
}
```

## Optional public harness

For governed operation set `RESEARCH_HUB_AGENT_POLICY` and supply the checkpoint
at initialization through `--checkpoint` or `RESEARCH_HUB_AGENT_CHECKPOINT`.
Keep the matching policy available on resume. The public `agent-collab-harness`
validates the full matching policy and checkpoint pair, including signatures.
V1 stores decisions at the top level. V2 stores them in `task.decisions`.
A workflow with no recorded or configured policy or checkpoint runs standalone.
A configured but unavailable or invalid engine fails closed and appears as
`misconfigured` in doctor output.

An `accept` decision is authoritative only when it comes from a signed public
harness checkpoint (with trusted keys in `AGENT_COLLAB_HUMAN_KEYS_JSON`) or
from a local TTY where the researcher types `accept <exact-action-hash>`.
A chat reply or hash prefix cannot provide that confirmation.
MCP never receives the local-TTY confirmation. Decline, revise, and cancel remain
direct human stop decisions and cannot broaden authority.

For MCP, set the server-side `RESEARCH_HUB_WORKFLOW_ROOT`. Callers can access
only `<trusted-root>/**/.research/workflow_state.yml`; a caller-provided path
cannot widen that boundary.

## Parent-only recovery

Ordinary CLI and MCP resume require spawn permission when policy is configured.
A spawn refusal alone leaves the workflow unchanged. A v1 or v2 checkpoint
request also refuses resume without creating a permanent workflow blocker,
even when a v2 slice still needs evidence. Resume never advances the checkpoint.
Retry after the checkpoint owner has completed the required update or advance.
The runtime checks policy again on each attempt. A policy stop still blocks
an idle workflow, and the executor requires its own successful preflight.

A saved blocker, including an old slice or generic policy message, cannot
establish its own cause. Resolve it through its original authorized procedure.

Use `workflow resume --parent-only --json` to check local continuation without
writing state or starting work. This CLI option requires a validated v2
`execute` task and a running workflow, zero active children, no blocker or
pending action, clean or recovered status, and no unresolved blocked attempt.
Review, wait, diagnosis, standalone and v1 inputs are ineligible. Policy must
return an action-level continue with no reasons or required checkpoint.

If spawning is allowed the check reports that decision unchanged. Otherwise,
the only exception is required independent review reserving the remaining
child slots below the effective cap. An omitted children_spawned counts as
zero. The result retains `spawn_allowed=false` in that case. Success leaves
all review, approval, checkpoint and ledger records unchanged. The generic
workspace executor checks policy separately and cannot use a review task.

## Recovery semantics

- Never replay a pending external action. Governed recovery preserves the
  pending record. Standalone crash recovery binds its reconciliation hold to
  the pending action hash. Recording that exact result can lift only this hold.
  Unrelated and older unbound blockers require separate resolution.
- Completed action hash: reject duplicate preparation.
- Decline or cancel: terminal non-success.
- Revise: blocked until a replacement pending action with a new hash exists.
- Retry bound exhausted: blocked with an explicit recovery condition.
- Release completion: accepted release authorization is mandatory.
