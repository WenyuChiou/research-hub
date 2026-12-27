# Workflow contract

This contract defines the resumable stage machine and its human decision gates.
The orchestrator may automate low-risk transitions, but it may not weaken a gate
because a tool makes an action easy.

## Stage machine

| Stage | Entry condition | Exit criteria | Typical next stage |
|---|---|---|---|
| `orient` | project root is known | manifests identify question/status, data, entrypoints, evidence, and unknowns | `scope` |
| `scope` | orientation evidence exists | researcher accepts the question, boundaries, inclusion/exclusion criteria, and constraints | `discover` |
| `discover` | scope decision is accepted | material needs map to executed search paths and observed outcomes; candidates are deduplicated/triaged; coverage limits are explicit | `synthesize` |
| `synthesize` | an auditable corpus exists | claims link to same-version source passages at their actual evidence level; assessed/total counts, contradictions, confidence, and unchecked gaps are explicit | `design` |
| `design` | evidence gaps and question are known | method, variables, assumptions, validation, and stopping rules are approved | `execute` |
| `execute` | design and resource authorization exist | reproducible runs and validated outputs exist; failures are retained | `write` |
| `write` | evidence artifacts are stable enough to cite | draft claims are source-linked and semantic review findings are resolved | `release` |
| `release` | verification checklist is complete | human authorizes the exact submission/release/merge and post-action checks pass | complete |

Skipping a stage requires a recorded reason and evidence that its exit criteria
were already satisfied. Never infer that evidence from a previous session alone.

Discovery/synthesis exits are bounded adequacy judgments for the accepted scope,
not proofs of comprehensive search or novelty. Failures/unknown tool payloads
cannot stand in for zero results; unresolved load-bearing needs require partial
status or continuation. Use `../../research-hub/references/research-protocol.md`
and `../../research-hub/references/source-claim-audit.md`. These instructions
strengthen existing stage evidence without changing the state-machine schema.

## Gate registry

| Gate | Required before | Minimum decision packet |
|---|---|---|
| `scope_commitment` | freezing the research question, corpus criteria, or evaluation target | alternatives, trade-offs, uncertainty, accepted scope |
| `external_write` | Zotero/NotebookLM/Drive/issue/email/account mutation outside approved local scope | exact target, fields/files, preview, rollback limits |
| `experiment_authorization` | costly, long, quota-consuming, or non-reversible experiment | command, resource/time estimate, stopping rule, expected artifacts |
| `semantic_revision` | changing scientific meaning in manuscript, rebuttal, claims, or conclusions | before/after meaning, supporting evidence, unresolved uncertainty |
| `release_authorization` | submission, publication, PR merge, tag/release, or destructive cleanup | final diff/artifacts, checks, destination, rollback/irreversibility |

The decision outcomes are `accept`, `decline`, `revise`, and `cancel`.

- `accept` authorizes only the described action, target, and bounds.
- `decline` forbids that action; a materially different alternative needs a new
  packet rather than a relabeled retry.
- `revise` blocks resume until a replacement action with a new action hash is
  recorded.
- `cancel` ends the workflow without interpreting cancellation as failure.

## Automatic actions

The orchestrator may proceed without a new gate for read-only inspection,
deterministic validation, local previews, and reversible writes already covered
by an accepted scope decision. Every automatic action still needs a logged tool,
input reference, result, and validation.

## Retry and resume

- Each action declares a bounded retry count; default maximum: two attempts.
- A retry must address a concrete failure and must not broaden scope.
- Store the next unexecuted action in `pending_action` before pausing.
- Match approval by `action_id`, exact scope, parameter/preview hashes, and
  resource bounds. `resume` keeps `waiting_for_human` (and any gated `pending_action`)
  paused unless a matching non-superseded `accept` decision (with matching `preview_hash`)
  is already recorded. A mismatch invalidates the approval and requires a new gate.
- When `decline`, `cancel`, or `revise` stops a workflow while `pending_external_action`
  is active, preserve its unresolved identity so `record_external_result` can still
  reconcile an already-dispatched external effect (`recovery_status: recovered`).
- Downstream stages (`execute`, `write`, `release`) require prior grounding (`write`
  and `release` require evidence beyond `scope_commitment` alone), verify disk existence
  + SHA-256 digests on all post-design `artifacts[]` and `.json` `evidence_packet_refs`,
  confine nested project briefs cleanly, and inspect any canonical `design_brief.md` on disk.
- Resume from verified artifacts when their bytes and relevant dependencies are
  unchanged. Rerun only affected validation when they changed.
- Never mark a stage complete from a tool's exit code alone; inspect the required
  artifact or result contract.
- `completed` and `cancelled` are terminal and require `pending_action: null`;
  `cancelled` must contain the scoped decision whose outcome is `cancel`.

## Privacy and secret handling

Never collect secrets through in-band elicitation or store them in
`.research/workflow_state.yml`. Credentials belong in the user's host secret
store or environment. State may record only that a capability was available or
unavailable, never the credential value.

## Degraded operation

If structured MCP elicitation is unavailable, present the same decision packet
in chat or the CLI. Chat and MCP prompts collect the choice. Record `decline`,
`revise` or `cancel` for the pending action. For `accept`, keep the gate pending
until a verified signed policy checkpoint for this gate and exact action hash
confirms approval or the researcher runs one block below and
types `accept <exact-action-hash>` at a local TTY.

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
research-hub workflow decide --interactive --state="$state" --outcome accept --actor="human:$researcherId" --rationale="$reason" --action-hash="$actionHash"
```

**PowerShell 7.3+**

```powershell
& {
    $state = Read-Host 'State path'
    $researcherId = Read-Host 'Researcher ID (no whitespace or prefix)'
    $reason = Read-Host 'Rationale (one line, 1-200 characters)'
    $actionHash = Read-Host 'Full action hash'
    research-hub workflow decide --interactive --state="$state" --outcome accept --actor="human:$researcherId" --rationale="$reason" --action-hash="$actionHash"
}
```

If a source or tool is unavailable, use a predeclared fallback only when it
preserves research scope and validation. Otherwise set `blocked` with the
missing capability and recovery condition.

## Executable state-manager invariants

Schema 1.1 adds trace and correlation IDs, an optional policy/checkpoint
reference and policy hash, evidence-packet references, action hashes, an
attempt-history ledger, a write-ahead `pending_external_action`, recovery
status, external-write completion ledger, and migration history.

- Persist an external action before invoking its adapter. A completed action
  hash is never prepared twice, and terminal workflows (`completed`,
  `cancelled`, `declined`) cannot prepare new pending external actions.
- Downstream stages (`execute`, `write`, `release`) require at least one prior
  post-design artifact (any canonical `design_brief.md` alone is excluded),
  action, decision, or evidence packet record in `validate`, and any referenced
  `design_brief.md` on disk must also pass readiness and SHA-256 checks.
- A crash with `pending_external_action` does not trigger an automatic retry;
  resume reports `reconcile_required`.
- `declined`, `cancelled`, and `completed` are terminal. Only `completed`
  is success, and it still requires accepted `release_authorization`.
- Retry exhaustion produces a blocker. It never widens the retry bound.
- Policy evaluation happens before resume when a policy is configured. Missing
  or invalid policy machinery fails closed.
