import { useEffect, useState } from "react";
import type { Translate } from "./i18n";

export function buildHumanApproveCommand(workspaceRoot?: string): string {
  const root = workspaceRoot?.trim() || "<workspace-root>";
  const escaped = root.replace(/(["$`])/g, "\\$1");
  return `research-hub open --root "${escaped}" --human-approve`;
}

/** Show the CLI's own choices without proposing a human decision. */
export function decisionHelp(kind: "task" | "action", id: string) {
  const selected = /^[A-Za-z0-9][A-Za-z0-9_-]*$/.test(id) ? " " + id : "";
  return `research-hub ${kind} decide${selected} --help`;
}

export function HumanApproveNotice({
  workspaceRoot,
  messageKey = "approvalUnavailable",
  commandPrompt,
  className = "small muted",
  t,
}: {
  workspaceRoot?: string;
  messageKey?: "approvalUnavailable" | "waiverHumanUnavailable";
  commandPrompt?: string;
  className?: string;
  t: Translate;
}) {
  const [copied, setCopied] = useState(false);
  const command = buildHumanApproveCommand(workspaceRoot);

  useEffect(() => {
    setCopied(false);
  }, [command]);

  return (
    <div className="human-approve-notice">
      {!commandPrompt && <p className={className}>{t(messageKey)}</p>}
      <div className="human-approve-cmd-row">
        <span className="small muted">{commandPrompt ?? t("approvalEnableCommand")}</span>{" "}
        <code>{command}</code>{" "}
        <button
          type="button"
          className="button secondary small"
          onClick={() => {
            void navigator.clipboard
              ?.writeText?.(command)
              ?.then(() => setCopied(true))
              .catch(() => {});
          }}
        >
          {copied ? t("commandCopied") : t("copyCommand")}
        </button>
      </div>
    </div>
  );
}
