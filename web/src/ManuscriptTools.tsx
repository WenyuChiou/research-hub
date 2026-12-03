import { useId, useState } from "react";
import {
  ApiError,
  api,
  auditProject,
  runManuscriptLedger,
  runRevisionTriad,
  runScopedPass,
  segment,
  type AuditReport,
} from "./api";
import {
  ErrorMessage,
  InspectJson,
  MutationForm,
  Panel,
  ReadText,
  SmallLabel,
} from "./components";
import {
  apiErrorCodeHint,
  impactReasonLabel,
  impactSectionLabel,
  paperAuthorityLabel,
  projectWarningLabel,
  type Translate,
} from "./i18n";
import type {
  Capability,
  DocxAuditMode,
  LedgerAction,
  LedgerResponse,
  ProjectDetail,
  ScopedPassMode,
  ScopedPassResponse,
  ScopedPassVerificationMode,
  TriadResponse,
  TriadStage,
} from "./types";

interface ImpactReport {
  ok: true;
  impacts: { source: string; affected: string[]; reason: string }[];
  stale_tasks: {
    task_id: string;
    status: string;
    reason: string;
    acceptance_current: false;
  }[];
  automatic_semantic_sync: false;
}

type WritingTab = "audit" | "ledger" | "triad" | "scoped-pass";

function splitCsvList(raw: string): string[] {
  return raw
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

interface ToolReportViewProps {
  ok: boolean;
  passedText: string;
  findingsText: string;
  ariaLabel: string;
  report: unknown;
  exitCode: number;
  adapterSha256: string;
  checkedFiles?: Record<string, string>;
  passDir?: string;
  t: Translate;
}

function WritingToolReportView({
  ok,
  passedText,
  findingsText,
  ariaLabel,
  report,
  exitCode,
  adapterSha256,
  checkedFiles,
  passDir,
  t,
}: ToolReportViewProps) {
  const checkedEntries = checkedFiles ? Object.entries(checkedFiles) : [];
  return (
    <section className="audit-report" aria-label={ariaLabel}>
      <div
        className={`notice ${ok ? "notice-success" : "notice-error"}`}
        role={ok ? "status" : "alert"}
      >
        <strong>{ok ? passedText : findingsText}</strong>
        <span>{t("semanticNotPerformed")}</span>
      </div>
      {passDir && (
        <div className="authority-reference writing-pass-dir">
          <SmallLabel>{t("scopedPassDirLabel")}</SmallLabel>
          <code>{passDir}</code>
        </div>
      )}
      <pre>
        {typeof report === "string"
          ? report
          : JSON.stringify(report, null, 2)}
      </pre>
      <details className="inspect">
        <summary>{t("taskDiagnostics")}</summary>
        <dl className="metadata">
          <dt>{t("checkExitCode")}</dt>
          <dd>{exitCode}</dd>
          <dt>{t("adapterFingerprint")}</dt>
          <dd>
            <code>{adapterSha256}</code>
          </dd>
          {checkedEntries.length > 0 && (
            <>
              <dt>{t("checkedFilesLabel")}</dt>
              <dd>
                <ul className="checked-files-list">
                  {checkedEntries.map(([path, hash]) => (
                    <li key={path}>
                      <code>{path}</code>{" "}
                      {hash && (
                        <small className="muted" title={hash}>
                          ({hash.slice(0, 12)}…)
                        </small>
                      )}
                    </li>
                  ))}
                </ul>
              </dd>
            </>
          )}
        </dl>
      </details>
    </section>
  );
}

export interface ManuscriptToolsProps {
  detail: ProjectDetail;
  writingCapability?: Capability;
  t: Translate;
  onSaved: (message: string) => Promise<void>;
}

/** Uses the writing adapter's current state and reports; scientific rules stay there. */
export function ManuscriptTools({
  detail,
  writingCapability,
  t,
  onSaved,
}: ManuscriptToolsProps) {
  const writingUnavailable = writingCapability?.status === "unavailable";
  const authorityStale = detail.warnings.some((w) =>
    w.startsWith("Manuscript authority needs review:"),
  );
  const [activeTab, setActiveTab] = useState<WritingTab>("audit");
  const [binding, setBinding] = useState<{
    path: string;
    state: unknown;
  } | null>(null);
  const [rebindSummary, setRebindSummary] = useState<Record<string, unknown> | null>(
    null,
  );
  const [audit, setAudit] = useState<AuditReport | null>(null);
  const [ledgerResult, setLedgerResult] = useState<LedgerResponse | null>(null);
  const [triadResult, setTriadResult] = useState<TriadResponse | null>(null);
  const [scopedPassResult, setScopedPassResult] = useState<ScopedPassResponse | null>(
    null,
  );
  const [impact, setImpact] = useState<ImpactReport | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);

  // Audit form state
  const [auditOperation, setAuditOperation] = useState<string>("state");
  const [candidatePath, setCandidatePath] = useState("");
  const [beforePath, setBeforePath] = useState("");
  const [proseDiff, setProseDiff] = useState(false);
  const [docxMode, setDocxMode] = useState<DocxAuditMode>("default");

  // Ledger form state
  const [ledgerAction, setLedgerAction] = useState<LedgerAction>("init");
  const [ledgerManuscript, setLedgerManuscript] = useState("");
  const [recordRuleText, setRecordRuleText] = useState("");
  const [ruleId, setRuleId] = useState("");
  const [ruleKind, setRuleKind] = useState("");
  const [ruleSeverity, setRuleSeverity] = useState("");
  const [scopeRoles, setScopeRoles] = useState("");
  const [extendedOutline, setExtendedOutline] = useState(false);
  const [forceLedger, setForceLedger] = useState(false);

  // Triad form state
  const [triadStage, setTriadStage] = useState<TriadStage>("working-draft");
  const [cleanRevision, setCleanRevision] = useState("");
  const [trackChangeFinal, setTrackChangeFinal] = useState("");
  const [triadResponsePath, setTriadResponsePath] = useState("");

  // Scoped pass form state
  const [scopedMode, setScopedMode] = useState<ScopedPassMode>("revise");
  const [verificationMode, setVerificationMode] =
    useState<ScopedPassVerificationMode>("auto");
  const [scopedManuscript, setScopedManuscript] = useState("");
  const [scopedTarget, setScopedTarget] = useState("");
  const [scopedTargetBlocks, setScopedTargetBlocks] = useState("");
  const [scopedFrozenBlocks, setScopedFrozenBlocks] = useState("");
  const [scopedTask, setScopedTask] = useState("");
  const [scopedPassDir, setScopedPassDir] = useState("");
  const [scopedVerifyReply, setScopedVerifyReply] = useState("");
  const [outboundGuard, setOutboundGuard] = useState(false);

  const idPrefix = useId();

  async function inspect(operation: "bind" | "rebind" | "impact") {
    setBusy(true);
    setError(null);
    try {
      if (operation === "bind") {
        const result = await api<{ ok: true; path: string; state: unknown }>(
          `/projects/${segment(detail.project.id)}/bind`,
          {},
        );
        setBinding(result);
        setRebindSummary(null);
        await onSaved(t("manuscriptBound"));
      } else if (operation === "rebind") {
        const result = await api<{
          ok: true;
          path: string;
          state: unknown;
          rebind_summary?: Record<string, unknown>;
        }>(`/projects/${segment(detail.project.id)}/rebind`, {});
        setBinding(result);
        setRebindSummary(result.rebind_summary ?? null);
        await onSaved(t("manuscriptRebound"));
      } else {
        const result = await api<ImpactReport>(
          `/projects/${segment(detail.project.id)}/impact`,
          {},
        );
        setImpact(result);
        await onSaved(t("impactUpdated"));
      }
    } catch (failure) {
      setError(failure);
    } finally {
      setBusy(false);
    }
  }

  const errorHint =
    error instanceof ApiError ? apiErrorCodeHint(error.code, t) : null;
  const authorityPath =
    detail.paper_authority?.relative_path ||
    detail.paper_authority?.path ||
    detail.paper_authority?.paper_dir;

  return (
    <Panel title={t("writingChecks")} className="writing-tools">
      <div className="tool-intro">
        <p>{t("writingAuthorityNote")}</p>
        {writingUnavailable && (
          <p className="notice" role="status">
            {t("writingAdapterUnavailable")}
            {writingCapability?.message ? ` (${writingCapability.message})` : ""}
          </p>
        )}
        {detail.paper_authority && (
          <div
            className={`authority-reference ${detail.paper_authority.status === "ambiguous" ? "notice notice-error" : ""}`}
            role={detail.paper_authority.status === "ambiguous" ? "alert" : "status"}
          >
            <SmallLabel>{t("paperAuthorityScope")}</SmallLabel>
            <strong>{paperAuthorityLabel(detail.paper_authority, t)}</strong>
            {authorityPath && <code>{authorityPath}</code>}
            {detail.paper_authority.warning && (
              <p className="small">
                {projectWarningLabel(detail.paper_authority.warning, t)}
              </p>
            )}
          </div>
        )}
        {authorityStale && (
          <p className="notice" role="status">
            {t("writingAuthorityRebindHint")}
          </p>
        )}
        <div className="button-row">
          <button
            className="button secondary"
            disabled={busy || writingUnavailable}
            onClick={() => void inspect("bind")}
          >
            {t("bindManuscript")}
          </button>
          <button
            className={`button ${authorityStale ? "primary" : "secondary"}`}
            disabled={busy || writingUnavailable}
            onClick={() => void inspect("rebind")}
          >
            {t("rebindManuscript")}
          </button>
          <button
            className="button secondary"
            disabled={busy}
            onClick={() => void inspect("impact")}
          >
            {t("inspectImpact")}
          </button>
        </div>
        {error !== null && (
          <>
            <ErrorMessage error={error} t={t} />
            {errorHint && <p className="small muted">{errorHint}</p>}
          </>
        )}
        {rebindSummary && (
          <section className="notice notice-success" aria-label={t("rebindSummaryTitle")}>
            <strong>{t("rebindSummaryTitle")}</strong>
            <dl className="metadata">
              {Object.entries(rebindSummary).map(([key, val]) => (
                <div key={key}>
                  <dt>{key}</dt>
                  <dd>
                    {Array.isArray(val)
                      ? val.length
                        ? val.map(String).join(", ")
                        : "0"
                      : typeof val === "object" && val !== null
                        ? JSON.stringify(val)
                        : String(val)}
                  </dd>
                </div>
              ))}
            </dl>
          </section>
        )}
        {(binding || detail.manuscript) && (
          <div className="authority-reference">
            <SmallLabel>{t("authorityStatePath")}</SmallLabel>
            <code>
              {binding?.path ??
                `.research/projects/${detail.project.id}/manuscript_state.json`}
            </code>
          </div>
        )}
        {(detail.manuscript || binding) && (
          <InspectJson
            title={t("authorityState")}
            value={detail.manuscript ?? binding?.state}
          />
        )}
      </div>

      <div className="writing-tabs" role="tablist" aria-label={t("writingChecks")}>
        {(
          [
            ["audit", t("writingTabAudit")],
            ["ledger", t("writingTabLedger")],
            ["triad", t("writingTabTriad")],
            ["scoped-pass", t("writingTabScopedPass")],
          ] as const
        ).map(([tabKey, tabLabel]) => (
          <button
            key={tabKey}
            type="button"
            role="tab"
            id={`${idPrefix}-tab-${tabKey}`}
            aria-selected={activeTab === tabKey}
            aria-controls={`${idPrefix}-panel-${tabKey}`}
            className={`writing-tab-btn${activeTab === tabKey ? " is-active" : ""}`}
            onClick={() => setActiveTab(tabKey)}
          >
            {tabLabel}
          </button>
        ))}
      </div>

      {activeTab === "audit" && (
        <div
          id={`${idPrefix}-panel-audit`}
          role="tabpanel"
          aria-labelledby={`${idPrefix}-tab-audit`}
        >
          <MutationForm
            t={t}
            submit={t("runWritingCheck")}
            note={t("auditScopeNote")}
            reset={false}
            successMessage={false}
            disabled={busy || writingUnavailable}
            fields={[]}
            onSubmit={async () => {
              const candidate = candidatePath.trim();
              const before = beforePath.trim();
              const report = await auditProject(detail.project.id, {
                operation: auditOperation,
                ...(candidate ? { candidate } : {}),
                ...(auditOperation === "candidate" && before ? { before } : {}),
                ...(auditOperation === "candidate" && proseDiff
                  ? { prose_diff: true }
                  : {}),
                ...(auditOperation === "docx" ? { docx_mode: docxMode } : {}),
              });
              setAudit(report);
              await onSaved(t("auditUpdated"));
            }}
          >
            <div className="field">
              <label htmlFor={`${idPrefix}-audit-op`}>
                {t("writingCheck")}
                <span aria-hidden="true" className="required-dot">
                  {" "}
                  ·
                </span>
              </label>
              <select
                id={`${idPrefix}-audit-op`}
                name="operation"
                value={auditOperation}
                onChange={(event) => setAuditOperation(event.target.value)}
              >
                <option value="state">{t("checkState")}</option>
                <option value="consistency">{t("checkConsistency")}</option>
                <option value="prose">{t("checkProse")}</option>
                <option value="candidate">{t("checkCandidate")}</option>
                <option value="docx">{t("checkDocx")}</option>
                <option value="regression">{t("checkRegression")}</option>
              </select>
            </div>
            <div className="field">
              <label htmlFor={`${idPrefix}-candidate`}>{t("candidatePath")}</label>
              <input
                id={`${idPrefix}-candidate`}
                name="candidate"
                value={candidatePath}
                onChange={(event) => setCandidatePath(event.target.value)}
                aria-describedby={`${idPrefix}-candidate-hint`}
              />
              <small id={`${idPrefix}-candidate-hint`}>{t("candidatePathHint")}</small>
            </div>
            {auditOperation === "candidate" && (
              <>
                <div className="field">
                  <label htmlFor={`${idPrefix}-before`}>{t("beforePath")}</label>
                  <input
                    id={`${idPrefix}-before`}
                    name="before"
                    value={beforePath}
                    onChange={(event) => setBeforePath(event.target.value)}
                    aria-describedby={`${idPrefix}-before-hint`}
                  />
                  <small id={`${idPrefix}-before-hint`}>{t("beforePathHint")}</small>
                </div>
                <div className="field field-checkbox">
                  <label className="checkbox-inline" htmlFor={`${idPrefix}-prose-diff`}>
                    <input
                      id={`${idPrefix}-prose-diff`}
                      type="checkbox"
                      name="prose_diff"
                      checked={proseDiff}
                      onChange={(event) => setProseDiff(event.target.checked)}
                    />
                    <span>{t("proseDiffLabel")}</span>
                  </label>
                </div>
              </>
            )}
            {auditOperation === "docx" && (
              <div className="field">
                <label htmlFor={`${idPrefix}-docx-mode`}>{t("docxModeLabel")}</label>
                <select
                  id={`${idPrefix}-docx-mode`}
                  name="docx_mode"
                  value={docxMode}
                  onChange={(event) =>
                    setDocxMode(event.target.value as DocxAuditMode)
                  }
                >
                  <option value="default">{t("docxModeDefault")}</option>
                  <option value="clean-submission">
                    {t("docxModeCleanSubmission")}
                  </option>
                  <option value="clean-labeled">{t("docxModeCleanLabeled")}</option>
                  <option value="track-changes">{t("docxModeTrackChanges")}</option>
                </select>
              </div>
            )}
          </MutationForm>
          {audit && (
            <WritingToolReportView
              ok={audit.ok}
              passedText={t("auditChecksPassed")}
              findingsText={t("auditFindings")}
              ariaLabel={t("auditReport")}
              report={audit.report}
              exitCode={audit.exit_code}
              adapterSha256={audit.adapter_sha256}
              checkedFiles={audit.checked_files ?? audit.checked_artifacts}
              t={t}
            />
          )}
        </div>
      )}

      {activeTab === "ledger" && (
        <div
          id={`${idPrefix}-panel-ledger`}
          role="tabpanel"
          aria-labelledby={`${idPrefix}-tab-ledger`}
        >
          <MutationForm
            t={t}
            submit={t("ledgerSubmit")}
            note={t("ledgerNote")}
            reset={false}
            successMessage={false}
            disabled={busy || writingUnavailable}
            fields={[]}
            onSubmit={async () => {
              const roles = splitCsvList(scopeRoles);
              const result = await runManuscriptLedger(detail.project.id, {
                action: ledgerAction,
                ...(ledgerManuscript.trim()
                  ? { manuscript: ledgerManuscript.trim() }
                  : {}),
                ...(ledgerAction === "record-rule" && recordRuleText.trim()
                  ? { record_rule: recordRuleText.trim() }
                  : {}),
                ...(ledgerAction === "record-rule" && ruleId.trim()
                  ? { rule_id: ruleId.trim() }
                  : {}),
                ...(ledgerAction === "record-rule" && ruleKind.trim()
                  ? { rule_kind: ruleKind.trim() }
                  : {}),
                ...(ledgerAction === "record-rule" && ruleSeverity.trim()
                  ? { rule_severity: ruleSeverity.trim() }
                  : {}),
                ...(ledgerAction === "record-rule" && roles.length > 0
                  ? { scope_roles: roles }
                  : {}),
                ...(extendedOutline ? { extended_outline: true } : {}),
                ...(forceLedger ? { force: true } : {}),
              });
              setLedgerResult(result);
              await onSaved(t("ledgerUpdated"));
            }}
          >
            <div className="field">
              <label htmlFor={`${idPrefix}-ledger-action`}>
                {t("ledgerAction")}
                <span aria-hidden="true" className="required-dot">
                  {" "}
                  ·
                </span>
              </label>
              <select
                id={`${idPrefix}-ledger-action`}
                name="action"
                value={ledgerAction}
                onChange={(event) =>
                  setLedgerAction(event.target.value as LedgerAction)
                }
              >
                <option value="init">{t("ledgerActionInit")}</option>
                <option value="sync">{t("ledgerActionSync")}</option>
                <option value="record-rule">{t("ledgerActionRecordRule")}</option>
              </select>
            </div>
            <div className="field">
              <label htmlFor={`${idPrefix}-ledger-ms`}>
                {t("ledgerManuscriptPath")}
              </label>
              <input
                id={`${idPrefix}-ledger-ms`}
                name="manuscript"
                value={ledgerManuscript}
                onChange={(event) => setLedgerManuscript(event.target.value)}
              />
            </div>
            {ledgerAction === "record-rule" && (
              <>
                <div className="field field-wide">
                  <label htmlFor={`${idPrefix}-rule-text`}>
                    {t("ledgerRecordRuleText")}
                    <span aria-hidden="true" className="required-dot">
                      {" "}
                      ·
                    </span>
                  </label>
                  <textarea
                    id={`${idPrefix}-rule-text`}
                    name="record_rule"
                    rows={2}
                    required
                    value={recordRuleText}
                    onChange={(event) => setRecordRuleText(event.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor={`${idPrefix}-rule-id`}>{t("ledgerRuleId")}</label>
                  <input
                    id={`${idPrefix}-rule-id`}
                    name="rule_id"
                    value={ruleId}
                    onChange={(event) => setRuleId(event.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor={`${idPrefix}-rule-kind`}>
                    {t("ledgerRuleKind")}
                  </label>
                  <input
                    id={`${idPrefix}-rule-kind`}
                    name="rule_kind"
                    value={ruleKind}
                    onChange={(event) => setRuleKind(event.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor={`${idPrefix}-rule-severity`}>
                    {t("ledgerRuleSeverity")}
                  </label>
                  <input
                    id={`${idPrefix}-rule-severity`}
                    name="rule_severity"
                    value={ruleSeverity}
                    onChange={(event) => setRuleSeverity(event.target.value)}
                  />
                </div>
                <div className="field">
                  <label htmlFor={`${idPrefix}-scope-roles`}>
                    {t("ledgerScopeRoles")}
                  </label>
                  <input
                    id={`${idPrefix}-scope-roles`}
                    name="scope_roles"
                    value={scopeRoles}
                    onChange={(event) => setScopeRoles(event.target.value)}
                  />
                </div>
              </>
            )}
            <div className="field field-checkbox">
              <label className="checkbox-inline" htmlFor={`${idPrefix}-ext-outline`}>
                <input
                  id={`${idPrefix}-ext-outline`}
                  type="checkbox"
                  name="extended_outline"
                  checked={extendedOutline}
                  onChange={(event) => setExtendedOutline(event.target.checked)}
                />
                <span>{t("ledgerExtendedOutline")}</span>
              </label>
              <label className="checkbox-inline" htmlFor={`${idPrefix}-ledger-force`}>
                <input
                  id={`${idPrefix}-ledger-force`}
                  type="checkbox"
                  name="force"
                  checked={forceLedger}
                  onChange={(event) => setForceLedger(event.target.checked)}
                />
                <span>{t("ledgerForce")}</span>
              </label>
            </div>
          </MutationForm>
          {ledgerResult && (
            <WritingToolReportView
              ok={ledgerResult.ok}
              passedText={t("ledgerPassed")}
              findingsText={t("ledgerFindings")}
              ariaLabel={t("ledgerTitle")}
              report={ledgerResult.report}
              exitCode={ledgerResult.exit_code}
              adapterSha256={ledgerResult.adapter_sha256}
              checkedFiles={ledgerResult.checked_files}
              t={t}
            />
          )}
        </div>
      )}

      {activeTab === "triad" && (
        <div
          id={`${idPrefix}-panel-triad`}
          role="tabpanel"
          aria-labelledby={`${idPrefix}-tab-triad`}
        >
          <MutationForm
            t={t}
            submit={t("triadSubmit")}
            note={t("triadNote")}
            reset={false}
            successMessage={false}
            disabled={busy || writingUnavailable}
            fields={[]}
            onSubmit={async () => {
              const result = await runRevisionTriad(detail.project.id, {
                stage: triadStage,
                ...(cleanRevision.trim()
                  ? { clean_revision: cleanRevision.trim() }
                  : {}),
                ...(trackChangeFinal.trim()
                  ? { track_change_final: trackChangeFinal.trim() }
                  : {}),
                ...(triadResponsePath.trim()
                  ? { response: triadResponsePath.trim() }
                  : {}),
              });
              setTriadResult(result);
              await onSaved(t("triadUpdated"));
            }}
          >
            <div className="field">
              <label htmlFor={`${idPrefix}-triad-stage`}>
                {t("triadStage")}
                <span aria-hidden="true" className="required-dot">
                  {" "}
                  ·
                </span>
              </label>
              <select
                id={`${idPrefix}-triad-stage`}
                name="stage"
                value={triadStage}
                onChange={(event) =>
                  setTriadStage(event.target.value as TriadStage)
                }
              >
                <option value="working-draft">{t("triadStageWorkingDraft")}</option>
                <option value="final">{t("triadStageFinal")}</option>
              </select>
            </div>
            <div className="field">
              <label htmlFor={`${idPrefix}-triad-clean`}>
                {t("triadCleanRevision")}
              </label>
              <input
                id={`${idPrefix}-triad-clean`}
                name="clean_revision"
                value={cleanRevision}
                onChange={(event) => setCleanRevision(event.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor={`${idPrefix}-triad-track`}>
                {t("triadTrackChangeFinal")}
              </label>
              <input
                id={`${idPrefix}-triad-track`}
                name="track_change_final"
                value={trackChangeFinal}
                onChange={(event) => setTrackChangeFinal(event.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor={`${idPrefix}-triad-response`}>
                {t("triadResponsePath")}
              </label>
              <input
                id={`${idPrefix}-triad-response`}
                name="response"
                value={triadResponsePath}
                onChange={(event) => setTriadResponsePath(event.target.value)}
              />
            </div>
          </MutationForm>
          {triadResult && (
            <WritingToolReportView
              ok={triadResult.ok}
              passedText={t("triadPassed")}
              findingsText={t("triadFindings")}
              ariaLabel={t("triadTitle")}
              report={triadResult.report}
              exitCode={triadResult.exit_code}
              adapterSha256={triadResult.adapter_sha256}
              checkedFiles={triadResult.checked_files}
              t={t}
            />
          )}
        </div>
      )}

      {activeTab === "scoped-pass" && (
        <div
          id={`${idPrefix}-panel-scoped-pass`}
          role="tabpanel"
          aria-labelledby={`${idPrefix}-tab-scoped-pass`}
        >
          <MutationForm
            t={t}
            submit={t("scopedPassSubmit")}
            note={t("scopedPassNote")}
            reset={false}
            successMessage={false}
            disabled={busy || writingUnavailable}
            fields={[]}
            onSubmit={async () => {
              const targets = splitCsvList(scopedTargetBlocks);
              const frozen = splitCsvList(scopedFrozenBlocks);
              const result = await runScopedPass(detail.project.id, {
                mode: scopedMode,
                verification_mode: verificationMode,
                ...(scopedManuscript.trim()
                  ? { manuscript: scopedManuscript.trim() }
                  : {}),
                ...(scopedTarget.trim() ? { target: scopedTarget.trim() } : {}),
                ...(targets.length > 0 ? { target_blocks: targets } : {}),
                ...(frozen.length > 0 ? { frozen_blocks: frozen } : {}),
                ...(scopedTask.trim() ? { task: scopedTask.trim() } : {}),
                ...(scopedPassDir.trim()
                  ? { pass_dir: scopedPassDir.trim() }
                  : {}),
                ...(scopedVerifyReply.trim()
                  ? { verify_reply: scopedVerifyReply.trim() }
                  : {}),
                ...(outboundGuard ? { outbound_guard: true } : {}),
              });
              setScopedPassResult(result);
              if (result.pass_dir && !scopedPassDir.trim()) {
                setScopedPassDir(result.pass_dir);
              }
              await onSaved(t("scopedPassUpdated"));
            }}
          >
            <div className="field">
              <label htmlFor={`${idPrefix}-scoped-mode`}>
                {t("scopedPassMode")}
              </label>
              <select
                id={`${idPrefix}-scoped-mode`}
                name="mode"
                value={scopedMode}
                onChange={(event) =>
                  setScopedMode(event.target.value as ScopedPassMode)
                }
              >
                <option value="plan">{t("scopedModePlan")}</option>
                <option value="draft">{t("scopedModeDraft")}</option>
                <option value="revise">{t("scopedModeRevise")}</option>
                <option value="proofread">{t("scopedModeProofread")}</option>
                <option value="review">{t("scopedModeReview")}</option>
              </select>
            </div>
            <div className="field">
              <label htmlFor={`${idPrefix}-scoped-verify-mode`}>
                {t("scopedVerificationMode")}
              </label>
              <select
                id={`${idPrefix}-scoped-verify-mode`}
                name="verification_mode"
                value={verificationMode}
                onChange={(event) =>
                  setVerificationMode(
                    event.target.value as ScopedPassVerificationMode,
                  )
                }
              >
                <option value="auto">{t("scopedVerifyAuto")}</option>
                <option value="strict_preservation">
                  {t("scopedVerifyStrict")}
                </option>
                <option value="curated_salience">
                  {t("scopedVerifySalience")}
                </option>
              </select>
            </div>
            <div className="field">
              <label htmlFor={`${idPrefix}-scoped-ms`}>
                {t("ledgerManuscriptPath")}
              </label>
              <input
                id={`${idPrefix}-scoped-ms`}
                name="manuscript"
                value={scopedManuscript}
                onChange={(event) => setScopedManuscript(event.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor={`${idPrefix}-scoped-target`}>
                {t("scopedTarget")}
              </label>
              <input
                id={`${idPrefix}-scoped-target`}
                name="target"
                value={scopedTarget}
                onChange={(event) => setScopedTarget(event.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor={`${idPrefix}-scoped-target-blocks`}>
                {t("scopedTargetBlocks")}
              </label>
              <input
                id={`${idPrefix}-scoped-target-blocks`}
                name="target_blocks"
                value={scopedTargetBlocks}
                onChange={(event) => setScopedTargetBlocks(event.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor={`${idPrefix}-scoped-frozen-blocks`}>
                {t("scopedFrozenBlocks")}
              </label>
              <input
                id={`${idPrefix}-scoped-frozen-blocks`}
                name="frozen_blocks"
                value={scopedFrozenBlocks}
                onChange={(event) => setScopedFrozenBlocks(event.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor={`${idPrefix}-scoped-pass-dir`}>
                {t("scopedPassDir")}
              </label>
              <input
                id={`${idPrefix}-scoped-pass-dir`}
                name="pass_dir"
                value={scopedPassDir}
                onChange={(event) => setScopedPassDir(event.target.value)}
              />
            </div>
            <div className="field">
              <label htmlFor={`${idPrefix}-scoped-verify-reply`}>
                {t("scopedVerifyReply")}
              </label>
              <input
                id={`${idPrefix}-scoped-verify-reply`}
                name="verify_reply"
                value={scopedVerifyReply}
                onChange={(event) => setScopedVerifyReply(event.target.value)}
              />
            </div>
            <div className="field field-wide">
              <label htmlFor={`${idPrefix}-scoped-task`}>{t("scopedTask")}</label>
              <textarea
                id={`${idPrefix}-scoped-task`}
                name="task"
                rows={2}
                value={scopedTask}
                onChange={(event) => setScopedTask(event.target.value)}
              />
            </div>
            <div className="field field-checkbox">
              <label className="checkbox-inline" htmlFor={`${idPrefix}-outbound-guard`}>
                <input
                  id={`${idPrefix}-outbound-guard`}
                  type="checkbox"
                  name="outbound_guard"
                  checked={outboundGuard}
                  onChange={(event) => setOutboundGuard(event.target.checked)}
                />
                <span>{t("scopedOutboundGuard")}</span>
              </label>
            </div>
          </MutationForm>
          {scopedPassResult && (
            <WritingToolReportView
              ok={scopedPassResult.ok}
              passedText={t("scopedPassPassed")}
              findingsText={t("scopedPassFindings")}
              ariaLabel={t("scopedPassTitle")}
              report={scopedPassResult.report}
              exitCode={scopedPassResult.exit_code}
              adapterSha256={scopedPassResult.adapter_sha256}
              checkedFiles={scopedPassResult.checked_files}
              passDir={scopedPassResult.pass_dir}
              t={t}
            />
          )}
        </div>
      )}

      {impact && (
        <section className="impact-report" aria-label={t("impactReport")}>
          <h3>{t("impactReport")}</h3>
          <p className="muted small">{t("impactScopeNote")}</p>
          {impact.impacts.length ? (
            impact.impacts.map((entry, index) => (
              <article
                className="impact-entry"
                key={`${entry.source}-${index}`}
              >
                <SmallLabel>{t("source")}</SmallLabel>
                <code>{entry.source}</code>
                <SmallLabel>{t("affectedRecords")}</SmallLabel>
                <ReadText
                  value={entry.affected.map((section) =>
                    impactSectionLabel(section, t),
                  )}
                />
                <ReadText value={impactReasonLabel(entry.reason, t)} />
              </article>
            ))
          ) : (
            <p className="small">{t("noImpacts")}</p>
          )}
          <h4>{t("staleAcceptance")}</h4>
          {impact.stale_tasks.length ? (
            impact.stale_tasks.map((task) => (
              <article className="impact-entry" key={task.task_id}>
                <code>{task.task_id}</code>
                <span className="badge warn">{t("acceptanceStale")}</span>
                <ReadText value={impactReasonLabel(task.reason, t)} />
              </article>
            ))
          ) : (
            <p className="small">{t("noStaleTasks")}</p>
          )}
          <InspectJson title={t("inspect")} value={impact} />
        </section>
      )}
    </Panel>
  );
}
