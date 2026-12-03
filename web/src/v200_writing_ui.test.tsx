import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  runApplyVerifiedPass,
  runFigureStyleAudit,
  runManuscriptCheck,
} from "./api";
import { en, translator, zhTW } from "./i18n";
import { ManuscriptTools } from "./ManuscriptTools";
import type { ProjectDetail } from "./types";

const sha = "c".repeat(64);

const jsonResponse = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const baseDetail: ProjectDetail = {
  ok: true,
  project: {
    id: "proj-v200",
    title: "v2.0.0 Writing Study",
    archetype: "empirical",
    goal: "Test Writing 2.0.0 tabs and API helpers.",
  },
  artifacts: [],
  records: [],
  tasks: [],
  actions: [],
  manuscript: { project: { id: "proj-v200" } },
  workflow: null,
  warnings: [],
};

describe("Writing 2.0.0 UI & API helpers", () => {
  beforeEach(() => {
    document.head.innerHTML = "";
    const meta = document.createElement("meta");
    meta.name = "research-hub-csrf-token";
    meta.content = "v200-csrf-token";
    document.head.appendChild(meta);
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("API helpers handle ok:false structured reports and bilingual keys exist", async () => {
    const tZh = translator("zh-TW");
    expect(tZh("writingTabCheck")).toBe(zhTW.writingTabCheck);
    expect(tZh("writingTabFigureStyle")).toBe(zhTW.writingTabFigureStyle);

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        jsonResponse(
          {
            ok: false,
            exit_code: 1,
            stage: "submission",
            status: "FINDINGS",
            report: { blocking_findings: [{ code: "COMP008" }] },
            adapter_sha256: sha,
            checked_files: { "paper.tex": sha },
            semantic_acceptance: "not_performed",
          },
          400,
        ),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          ok: true,
          exit_code: 0,
          dry_run: true,
          in_place: false,
          pass_dir: ".research/projects/proj-v200/writing_passes/pass-1",
          before_sha256: sha,
          after_sha256: sha,
          report: { status: "DRY_RUN", blocks_updated: 1 },
          adapter_sha256: sha,
          checked_files: { "study.docx": sha },
          semantic_acceptance: "not_performed",
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse(
          {
            ok: false,
            exit_code: 1,
            min_width: 900,
            report: { status: "FINDINGS", findings: [{ code: "FIG003" }] },
            adapter_sha256: sha,
            checked_files: { "plot.py": sha },
            semantic_acceptance: "not_performed",
          },
          400,
        ),
      );
    vi.stubGlobal("fetch", fetchMock);

    const chk = await runManuscriptCheck("proj-v200", { stage: "submission" });
    expect(chk.ok).toBe(false);
    expect(chk.stage).toBe("submission");

    const applied = await runApplyVerifiedPass("proj-v200", {
      pass_dir: ".research/projects/proj-v200/writing_passes/pass-1",
      dry_run: true,
    });
    expect(applied.ok).toBe(true);
    expect(applied.dry_run).toBe(true);

    const fig = await runFigureStyleAudit("proj-v200", {
      paths: ["plot.py"],
      min_width: 900,
    });
    expect(fig.ok).toBe(false);
    expect(fig.checked_files).toEqual({ "plot.py": sha });
  });

  it("renders Unified check, Figure style, and Apply verified pass inside Scoped pass", async () => {
    const user = userEvent.setup();
    const tEn = translator("en");
    const onSaved = vi.fn().mockResolvedValue(undefined);
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        jsonResponse({
          ok: true,
          exit_code: 0,
          stage: "revision",
          status: "PASS_WITH_DIAGNOSTICS",
          report: { status: "PASS_WITH_DIAGNOSTICS" },
          adapter_sha256: sha,
          checked_files: { "paper.md": sha },
          semantic_acceptance: "not_performed",
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          ok: true,
          exit_code: 0,
          min_width: 1000,
          report: { status: "PASS", findings: [] },
          adapter_sha256: sha,
          checked_files: { "fig1.png": sha },
          semantic_acceptance: "not_performed",
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          ok: true,
          exit_code: 0,
          pass_dir: ".research/projects/proj-v200/writing_passes/pass-01",
          report: { status: "ENVELOPE_READY" },
          adapter_sha256: sha,
          checked_files: { "manuscript.md": sha },
          semantic_acceptance: "not_performed",
        }),
      )
      .mockResolvedValueOnce(
        jsonResponse({
          ok: true,
          exit_code: 0,
          dry_run: true,
          in_place: false,
          pass_dir: ".research/projects/proj-v200/writing_passes/pass-01",
          output: null,
          before_sha256: sha,
          after_sha256: sha,
          report: { status: "DRY_RUN", blocks_updated: 1 },
          adapter_sha256: sha,
          checked_files: { "manuscript.md": sha },
          semantic_acceptance: "not_performed",
        }),
      );
    vi.stubGlobal("fetch", fetchMock);

    render(
      <ManuscriptTools
        detail={baseDetail}
        writingCapability={{ status: "available", message: "Verified writing adapter 1.0.0" }}
        t={tEn}
        onSaved={onSaved}
      />,
    );

    // 1. Unified check tab
    await user.click(screen.getByRole("tab", { name: en.writingTabCheck }));
    await user.selectOptions(screen.getByLabelText(en.checkStageLabel), "revision");
    await user.click(screen.getByRole("button", { name: en.checkSubmit }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(en.checkUpdated));
    expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/projects/proj-v200/check");
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
      stage: "revision",
    });

    // 2. Figure style tab
    await user.click(screen.getByRole("tab", { name: en.writingTabFigureStyle }));
    await user.clear(screen.getByLabelText(en.figureStyleMinWidth));
    await user.type(screen.getByLabelText(en.figureStyleMinWidth), "1000");
    await user.type(screen.getByLabelText(en.figureStylePaths), "fig1.png");
    await user.click(screen.getByRole("button", { name: en.figureStyleSubmit }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(en.figureStyleUpdated));
    expect(fetchMock.mock.calls[1][0]).toBe("/api/v1/projects/proj-v200/figure-style");
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({
      paths: ["fig1.png"],
      min_width: 1000,
    });

    // 3. Scoped pass -> Apply verified pass (dry_run checked by default)
    await user.click(screen.getByRole("tab", { name: en.writingTabScopedPass }));
    await user.type(screen.getByLabelText(en.scopedTarget), "Results");
    await user.click(screen.getByRole("button", { name: en.scopedPassSubmit }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(en.scopedPassUpdated));

    const dryRunCheckbox = screen.getByLabelText(en.applyPassDryRun) as HTMLInputElement;
    expect(dryRunCheckbox.checked).toBe(true);
    await user.click(screen.getByRole("button", { name: en.applyPassSubmit }));
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith(en.applyPassUpdated));
    expect(fetchMock.mock.calls[3][0]).toBe("/api/v1/projects/proj-v200/apply-pass");
    expect(JSON.parse(String(fetchMock.mock.calls[3][1]?.body))).toMatchObject({
      pass_dir: ".research/projects/proj-v200/writing_passes/pass-01",
      dry_run: true,
      docx_mode: "track-changes",
    });
    expect(screen.getByText(en.applyPassDryRunPassed)).toBeVisible();
  });
});
