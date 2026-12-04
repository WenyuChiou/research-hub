import {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type Dispatch,
  type FormEvent,
  type SetStateAction,
} from "react";
import { createPortal } from "react-dom";
import { ApiError, api, recoverCsrfIfForbidden, segment } from "./api";
import { ResearchHubLogo } from "./BrandIcons";
import { acquireModalBackgroundLock } from "./CommandPalette";
import type { Locale } from "./types";

export interface AgentEngineInfo {
  id: string;
  label: string;
  available: boolean;
}

export interface AgentProposedAction {
  type: string;
  source_id?: string;
  title?: string;
  tags?: string[];
  category?: string;
  decision?: string;
  dry_run?: boolean;
  summary: string;
}

export interface AgentKnowledgeSummary {
  sources: number;
  fullText: number;
  claims: number;
  artifacts: number;
}

export interface AgentMessage {
  id: string;
  role: "user" | "assistant";
  text: string;
  engine?: string;
}

export interface AgentChatSession {
  messages: AgentMessage[];
  pendingPlan: {
    actions: AgentProposedAction[];
    planDigest: string;
  } | null;
  input: string;
  engine: string;
  error: string | null;
  busy: boolean;
  applying: boolean;
  seq: number;
}

export function createEmptyAgentSession(): AgentChatSession {
  return {
    messages: [],
    pendingPlan: null,
    input: "",
    engine: "auto",
    error: null,
    busy: false,
    applying: false,
    seq: 0,
  };
}

const COPY = {
  "zh-TW": {
    title: "AI 研究助理",
    subtitle: "依文獻書目與整理詮釋資料（最多 60 筆、非全文與主張內容）整理標籤、篩選狀態與 Zotero / NotebookLM 同步。",
    emptyHeadline: "需要協助整理哪些文獻？",
    engineLabel: "引擎",
    placeholder: "下達整理標籤、分類、篩選或 Zotero／NotebookLM 同步指令…",
    send: "傳送指令",
    sending: "處理中…",
    pendingPlanTitle: "待確認的變更提案",
    confirmApply: "✓ 確認執行",
    applying: "套用中…",
    cancelPlan: "✕ 取消",
    appliedDone: (n: number) => `✓ 已成功套用 ${n} 項變更並重新同步工作區。`,
    appliedPartial: (failed: number) => `⚠ 整合執行部分失敗（共 ${failed} 筆項目未能完成，請檢查上方錯誤或明細）。`,
    close: "關閉 AI 助理",
    unavailableSuffix: "（未安裝）",
    sendHint: "Enter 傳送 · Shift+Enter 換行",
    knowledgeBtn: "輸入範圍",
    knowledgeNote: "模型實際輸入：最多 60 筆書目與整理詮釋資料（唯讀目錄；不會讀取 PDF 全文或主張內容）。",
    knowledgeSummary: (k: AgentKnowledgeSummary) =>
      `工作區已存 ${k.sources} 篇文獻（模型見書目詮釋資料，最多 60 筆）`,
    knowledgeLabels: {
      sources: "工作區文獻",
      fullText: "全文註記（未傳入）",
      claims: "主張（未傳入）",
      artifacts: "專案檔案（未傳入）",
    },
    swapLeft: "將 AI 助理移至左側",
    swapRight: "將 AI 助理移至右側",
    chips: [
      "列出目前文獻狀態",
      "產生 NLM 匯入包",
      "預覽同步 Zotero",
      "產生 Obsidian 筆記",
    ],
  },
  en: {
    title: "AI Assistant",
    subtitle: "Plan tag curations, screening updates, and Zotero / NotebookLM sync using bibliographic metadata (up to 60 sources; metadata-only).",
    emptyHeadline: "Where should we begin?",
    engineLabel: "Engine",
    placeholder: "Curate tags, categories, screening decisions, or preview Zotero / NotebookLM sync…",
    send: "Send",
    sending: "Planning…",
    pendingPlanTitle: "Proposed changes awaiting confirmation",
    confirmApply: "✓ Confirm & Apply",
    applying: "Applying…",
    cancelPlan: "✕ Dismiss",
    appliedDone: (n: number) => `✓ Applied ${n} action(s) and refreshed workspace.`,
    appliedPartial: (failed: number) => `⚠ Integration finished with ${failed} failed item(s). Check source diagnostics before retrying.`,
    close: "Close AI Assistant",
    unavailableSuffix: " (not installed)",
    sendHint: "Enter to send · Shift+Enter for newline",
    knowledgeBtn: "Input scope",
    knowledgeNote: "Model input: bibliographic & curation metadata for up to 60 sources (PDF full texts, claims, and local files are not sent).",
    knowledgeSummary: (k: AgentKnowledgeSummary) =>
      `${k.sources} saved papers (assistant sees metadata only, max 60)`,
    knowledgeLabels: {
      sources: "Saved papers",
      fullText: "Full-text (not sent)",
      claims: "Claims (not sent)",
      artifacts: "Files (not sent)",
    },
    swapLeft: "Move chat to left",
    swapRight: "Move chat to right",
    chips: [
      "List current paper inventory",
      "Bundle NotebookLM pack",
      "Preview sync Zotero",
      "Generate Obsidian pack",
    ],
  },
} as const;

export function AgentChatDrawer({
  open,
  onClose,
  projectId,
  projectTitle,
  locale,
  onApplied,
  docked = false,
  dockSide = "right",
  onToggleDockSide,
  knowledge,
  session: controlledSession,
  onSessionChange,
}: {
  open: boolean;
  onClose: () => void;
  projectId: string;
  projectTitle?: string;
  locale: Locale;
  onApplied: (notice: string) => Promise<void>;
  docked?: boolean;
  dockSide?: "left" | "right";
  onToggleDockSide?: () => void;
  knowledge?: AgentKnowledgeSummary;
  session?: AgentChatSession;
  onSessionChange?: (targetProjectId: string, updater: (prev: AgentChatSession) => AgentChatSession) => void;
}) {
  const c = COPY[locale === "zh-TW" ? "zh-TW" : "en"];
  const titleId = useId();
  const knowledgePopoverId = useId();
  const backdropRef = useRef<HTMLDivElement>(null);
  const knowledgeGroupRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const messagesEndRef = useRef<HTMLDivElement>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);

  const [engines, setEngines] = useState<AgentEngineInfo[]>([
    { id: "auto", label: "Auto (Fast + CLI)", available: true },
    { id: "fast", label: "Workspace Fast Commander", available: true },
  ]);
  const [localSession, setLocalSession] = useState<AgentChatSession>(createEmptyAgentSession);
  const session = controlledSession ?? localSession;
  const updateSession = (
    targetProjectId: string,
    updater: (prev: AgentChatSession) => AgentChatSession,
  ) => {
    if (onSessionChange) {
      onSessionChange(targetProjectId, updater);
    } else if (targetProjectId === projectIdRef.current) {
      setLocalSession(updater);
    }
  };
  const setSessionField: Dispatch<SetStateAction<AgentChatSession>> = (value) => {
    const updater =
      typeof value === "function"
        ? (value as (prev: AgentChatSession) => AgentChatSession)
        : () => value;
    updateSession(projectId, updater);
  };

  const [knowledgeOpen, setKnowledgeOpen] = useState(false);
  const projectIdRef = useRef(projectId);
  projectIdRef.current = projectId;
  const busy = session.busy;
  const applying = session.applying;

  useEffect(() => {
    if (!controlledSession) {
      setLocalSession(createEmptyAgentSession());
    }
    setKnowledgeOpen(false);
  }, [projectId, Boolean(controlledSession)]);

  useLayoutEffect(() => {
    if (!open) return;
    previousFocusRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    inputRef.current?.focus();
    return () => {
      const target = previousFocusRef.current;
      previousFocusRef.current = null;
      if (target) {
        queueMicrotask(() => {
          if (target.isConnected && !target.closest("[inert]")) {
            target.focus();
          }
        });
      }
    };
  }, [open, docked]);

  useEffect(() => {
    if (!open || !knowledgeOpen) return;
    const onPointerDown = (event: PointerEvent) => {
      if (
        knowledgeGroupRef.current &&
        event.target instanceof Node &&
        !knowledgeGroupRef.current.contains(event.target)
      ) {
        setKnowledgeOpen(false);
      }
    };
    window.addEventListener("pointerdown", onPointerDown);
    return () => window.removeEventListener("pointerdown", onPointerDown);
  }, [open, knowledgeOpen]);

  useEffect(() => {
    if (!open) return;
    if (docked) {
      if (!knowledgeOpen) return;
      const onEscape = (event: KeyboardEvent) => {
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          setKnowledgeOpen(false);
        }
      };
      window.addEventListener("keydown", onEscape);
      return () => window.removeEventListener("keydown", onEscape);
    }
    const release = acquireModalBackgroundLock(backdropRef.current);
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        if (knowledgeOpen) {
          setKnowledgeOpen(false);
        } else {
          onClose();
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      release();
    };
  }, [open, docked, knowledgeOpen, onClose]);

  useEffect(() => {
    if (!open || !projectId) return;
    const controller = new AbortController();
    api<{ ok: boolean; available_engines?: AgentEngineInfo[] }>(
      `/projects/${segment(projectId)}/integrations/agent/status`,
      undefined,
      controller.signal,
    )
      .then((res) => {
        if (Array.isArray(res.available_engines) && res.available_engines.length > 0) {
          setEngines(res.available_engines);
        }
      })
      .catch(() => {
        /* Fallback defaults remain active. */
      });
    return () => controller.abort();
  }, [open, projectId]);

  useEffect(() => {
    if (typeof messagesEndRef.current?.scrollIntoView === "function") {
      messagesEndRef.current.scrollIntoView({ behavior: "smooth" });
    }
  }, [session.messages, session.pendingPlan]);

  if (!open) return null;

  async function sendText(rawText: string) {
    const trimmed = rawText.trim();
    if (!trimmed || !projectId || busy || applying) return;
    const reqProject = projectId;
    const reqEngine = session.engine;
    updateSession(reqProject, (prev) => {
      const nextSeq = prev.seq + 1;
      return {
        ...prev,
        busy: true,
        error: null,
        pendingPlan: null,
        input: "",
        seq: nextSeq,
        messages: [...prev.messages, { id: `u-${nextSeq}`, role: "user", text: trimmed }],
      };
    });

    try {
      const res = await api<{
        ok: true;
        engine_used: string;
        reply: string;
        proposed_actions: AgentProposedAction[];
        plan_digest: string;
      }>(`/projects/${segment(reqProject)}/integrations/agent/chat`, {
        message: trimmed,
        engine: reqEngine,
      });
      updateSession(reqProject, (prev) => {
        const nextSeq = prev.seq + 1;
        return {
          ...prev,
          busy: false,
          seq: nextSeq,
          messages: [
            ...prev.messages,
            {
              id: `a-${nextSeq}`,
              role: "assistant",
              text: res.reply,
              engine: res.engine_used,
            },
          ],
          pendingPlan:
            Array.isArray(res.proposed_actions) && res.proposed_actions.length > 0
              ? {
                  actions: res.proposed_actions,
                  planDigest: res.plan_digest,
                }
              : null,
        };
      });
    } catch (err) {
      void recoverCsrfIfForbidden(err);
      updateSession(reqProject, (prev) => ({
        ...prev,
        busy: false,
        error: err instanceof ApiError ? err.message : String(err),
      }));
    }
  }

  async function confirmPlan() {
    const plan = session.pendingPlan;
    if (!plan || !projectId || applying) return;
    const reqProject = projectId;
    updateSession(reqProject, (prev) => ({ ...prev, applying: true, error: null }));
    try {
      const res = await api<{
        ok: true;
        applied_count: number;
        results?: { type: string; ok: boolean; detail?: { status?: string; failed_count?: number } }[];
      }>(
        `/projects/${segment(reqProject)}/integrations/agent/apply`,
        {
          proposed_actions: plan.actions,
          expected_plan_digest: plan.planDigest,
        },
      );
      const failedTotal = (res.results ?? []).reduce((sum, item) => {
        const st = item.detail?.status;
        if (st === "failed" || st === "partial_failure") {
          return sum + Math.max(1, Number(item.detail?.failed_count ?? 1));
        }
        return sum;
      }, 0);
      const msg = failedTotal > 0 ? c.appliedPartial(failedTotal) : c.appliedDone(res.applied_count);
      updateSession(reqProject, (prev) => {
        const nextSeq = prev.seq + 1;
        return {
          ...prev,
          applying: false,
          seq: nextSeq,
          pendingPlan: null,
          messages: [...prev.messages, { id: `sys-${nextSeq}`, role: "assistant", text: msg }],
        };
      });
      await onApplied(msg);
    } catch (err) {
      void recoverCsrfIfForbidden(err);
      updateSession(reqProject, (prev) => ({
        ...prev,
        applying: false,
        error: err instanceof ApiError ? err.message : String(err),
      }));
    }
  }

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    void sendText(session.input);
  }

  const resolvedKnowledge = knowledge ?? { sources: 0, fullText: 0, claims: 0, artifacts: 0 };

  const panelContent = (
    <>
      <header className="agent-ide-tabbar">
        <div className="agent-ide-tab-active">
          <ResearchHubLogo size={14} />
          <h2 id={titleId} className="agent-ide-tab-title">
            {c.title}
          </h2>
          <button
            type="button"
            className="agent-close-btn"
            onClick={onClose}
            aria-label={c.close}
          >
            ✕
          </button>
        </div>

        <div className="agent-ide-tabbar-actions" ref={knowledgeGroupRef}>
          <button
            type="button"
            className="agent-knowledge-trigger"
            aria-expanded={knowledgeOpen}
            aria-controls={knowledgeOpen ? knowledgePopoverId : undefined}
            onClick={() => setKnowledgeOpen((openState) => !openState)}
          >
            <span>{c.knowledgeBtn}</span>
            <span aria-hidden="true">{knowledgeOpen ? "▴" : "▾"}</span>
          </button>
          {docked && onToggleDockSide && (
            <button
              type="button"
              className="agent-dock-swap-btn"
              onClick={onToggleDockSide}
              aria-label={dockSide === "right" ? c.swapLeft : c.swapRight}
              data-tooltip={dockSide === "right" ? c.swapLeft : c.swapRight}
              data-tooltip-pos="bottom-end"
            >
              ⇄
            </button>
          )}
          {knowledgeOpen && (
            <div
              id={knowledgePopoverId}
              className="agent-knowledge-popover"
              role="region"
              aria-label={c.knowledgeBtn}
            >
              {projectTitle && <strong className="small">{projectTitle}</strong>}
              <p className="small muted" style={{ margin: 0 }}>{c.knowledgeNote}</p>
              <div className="agent-knowledge-grid">
                <div className="agent-knowledge-stat">
                  <strong>{resolvedKnowledge.sources}</strong>
                  <span>{c.knowledgeLabels.sources}</span>
                </div>
                <div className="agent-knowledge-stat">
                  <strong>{resolvedKnowledge.fullText}</strong>
                  <span>{c.knowledgeLabels.fullText}</span>
                </div>
                <div className="agent-knowledge-stat">
                  <strong>{resolvedKnowledge.claims}</strong>
                  <span>{c.knowledgeLabels.claims}</span>
                </div>
                <div className="agent-knowledge-stat">
                  <strong>{resolvedKnowledge.artifacts}</strong>
                  <span>{c.knowledgeLabels.artifacts}</span>
                </div>
              </div>
            </div>
          )}
        </div>
      </header>

      <div className="agent-messages" aria-live="polite">
        {session.messages.length === 0 && !session.error && (
          <div className="agent-empty-state">
            <p className="agent-empty-headline">{c.emptyHeadline}</p>
            <p className="agent-empty-sub">{c.subtitle}</p>
            <span className="small muted">{c.knowledgeSummary(resolvedKnowledge)}</span>
          </div>
        )}
        {session.messages.map((msg) => (
          <div key={msg.id} className={`agent-msg is-${msg.role}`}>
            <div>{msg.text}</div>
            {msg.engine && (
              <span className="agent-msg-meta">
                {c.engineLabel}: {msg.engine}
              </span>
            )}
          </div>
        ))}
        {session.error && (
          <div className="sync-receipt is-error" role="alert">
            {session.error}
          </div>
        )}
        <div ref={messagesEndRef} />
      </div>

      {session.pendingPlan && (
        <div className="agent-plan-card" role="region" aria-label={c.pendingPlanTitle}>
          <div className="agent-plan-header">
            <span>{c.pendingPlanTitle} ({session.pendingPlan.actions.length})</span>
          </div>
          <ol className="agent-plan-list">
            {session.pendingPlan.actions.map((act, idx) => (
              <li key={idx}>
                <code>{act.type}</code> — {act.summary}
              </li>
            ))}
          </ol>
          <div className="agent-plan-actions">
            <button
              type="button"
              className="button primary small"
              disabled={applying}
              onClick={() => void confirmPlan()}
            >
              {applying ? c.applying : c.confirmApply}
            </button>
            <button
              type="button"
              className="button secondary small"
              disabled={applying}
              onClick={() => setSessionField((prev) => ({ ...prev, pendingPlan: null }))}
            >
              {c.cancelPlan}
            </button>
          </div>
        </div>
      )}

      <form className="agent-composer-wrap" onSubmit={handleSubmit}>
        <div className="agent-composer-card">
          <div className="agent-composer-lip">
            {c.chips.map((chip) => (
              <button
                key={chip}
                type="button"
                className="agent-chip-btn"
                disabled={busy || applying}
                onClick={() => void sendText(chip)}
              >
                {chip}
              </button>
            ))}
          </div>
          <textarea
            ref={inputRef}
            value={session.input}
            onChange={(event) => {
              const nextVal = event.target.value;
              setSessionField((prev) => ({ ...prev, input: nextVal }));
            }}
            placeholder={c.placeholder}
            disabled={busy || applying}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                event.preventDefault();
                void sendText(session.input);
              }
            }}
          />
          <div className="agent-composer-footer">
            <label style={{ display: "inline-flex", alignItems: "center", gap: "0.35rem" }}>
              <span className="sr-only">{c.engineLabel}</span>
              <select
                className="agent-engine-select"
                aria-label={c.engineLabel}
                value={session.engine}
                onChange={(event) => {
                  const nextEngine = event.target.value;
                  setSessionField((prev) => ({ ...prev, engine: nextEngine }));
                }}
              >
                {engines.map((item) => (
                  <option key={item.id} value={item.id} disabled={!item.available}>
                    {item.label}
                    {!item.available ? c.unavailableSuffix : ""}
                  </option>
                ))}
              </select>
            </label>
            <div style={{ display: "inline-flex", alignItems: "center", gap: "0.5rem" }}>
              <span className="small muted">{c.sendHint}</span>
              <button
                type="submit"
                className="agent-send-circle"
                aria-label={busy ? c.sending : c.send}
                disabled={!session.input.trim() || busy || applying}
              >
                {busy ? "…" : "↑"}
              </button>
            </div>
          </div>
        </div>
      </form>
    </>
  );

  if (docked) {
    return (
      <aside className="agent-dock-pane" aria-labelledby={titleId}>
        {panelContent}
      </aside>
    );
  }

  return createPortal(
    <div
      ref={backdropRef}
      className="agent-drawer-backdrop"
      role="presentation"
      onClick={(event) => {
        if (event.target === backdropRef.current) onClose();
      }}
    >
      <section
        className="agent-drawer"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
      >
        {panelContent}
      </section>
    </div>,
    document.body,
  );
}
