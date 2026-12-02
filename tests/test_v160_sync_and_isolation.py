"""v1.6.0 tests for LLM CLI isolation, Zotero preview gate, sync resilience,
credential decryption, MLA inline citations, and PyPI SHA-256 verification.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import yaml

import pytest

from research_hub.workspace.core import Workspace, WorkspaceError
from research_hub.workspace.integrations import LocalIntegrationsManager
from research_hub.workspace.sync_hooks import WorkspaceSyncHooks


def _seed_project(root: Path, *, num_sources: int = 2) -> tuple[Workspace, list[str]]:
    ws = Workspace(root)
    ws.create_project(
        id="proj-v160",
        title="v1.6.0 Sync & Isolation",
        archetype="review",
        goal="Verify isolation, preview gate, and sync resilience",
    )
    ids: list[str] = []
    for idx in range(1, num_sources + 1):
        rec = ws.add_record(
            "proj-v160",
            kind="source",
            data={
                "title": f"Hydrology Study {idx:03d}",
                "locator": f"https://example.org/paper/{idx}",
                "year": "2025",
                "doi": f"10.1000/v160-{idx:03d}",
                "authors": "Doe, Jane; Roe, Alex",
                "summary": f"Abstract for paper {idx}",
            },
        )
        ids.append(rec["id"])
    return ws, ids


def _setup_sync_hooks(tmp_path: Path, *, num_sources: int = 2) -> tuple[Workspace, WorkspaceSyncHooks, Path, Path, list[str]]:
    ws, ids = _seed_project(tmp_path / "ws", num_sources=num_sources)
    kb_root = tmp_path / "kb"
    nlm_dir = kb_root / ".research_hub" / "nlm_sessions"
    nlm_dir.mkdir(parents=True, exist_ok=True)
    state_file = nlm_dir / "state.json"
    state_file.write_text('{"cookies":[{"name":"SID","value":"ok","domain":".google.com"}]}', encoding="utf-8")

    cfg_path = tmp_path / "cfg" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({"knowledge_base": {"root": str(kb_root)}}), encoding="utf-8")

    integrations = LocalIntegrationsManager(cfg_path)
    integrations.save_credentials(
        {"zotero_library_id": "555123", "zotero_library_type": "user", "zotero_api_key": "zot-v160-secret"}
    )
    hooks = WorkspaceSyncHooks(ws, integrations)
    return ws, hooks, state_file, cfg_path, ids


# ---------------------------------------------------------------------------
# 1. llm_cli.py: Gemini auto-select removal, no_tools=True, CODEX_PATH & shim
# ---------------------------------------------------------------------------


def test_detect_llm_cli_never_auto_selects_gemini(monkeypatch):
    from research_hub.llm_cli import _BUILTIN_ADAPTERS, detect_llm_cli, invoke_llm_cli

    monkeypatch.delenv("CODEX_PATH", raising=False)
    assert "gemini" in _BUILTIN_ADAPTERS
    assert _BUILTIN_ADAPTERS["gemini"]["read_only_no_tools"] is False

    with patch("shutil.which", side_effect=lambda name: "/usr/bin/gemini" if name == "gemini" else None):
        assert detect_llm_cli() is None
        assert detect_llm_cli(no_tools=True) is None

    with pytest.raises(RuntimeError, match="no-tool"):
        invoke_llm_cli("gemini", "hello", no_tools=True)

    # Explicit non-isolated invocation still works for backwards compatibility
    proc = MagicMock(returncode=0, stdout="ok", stderr="")
    with (
        patch("shutil.which", return_value="/usr/bin/gemini"),
        patch("subprocess.run", return_value=proc),
    ):
        assert invoke_llm_cli("gemini", "hello", no_tools=False) == "ok"


def test_llm_cli_honors_codex_path_and_shim_launcher(tmp_path: Path, monkeypatch):
    from research_hub.llm_cli import _resolve_codex_launcher, detect_llm_cli, invoke_llm_cli

    npm_dir = tmp_path / "npm"
    codex_js = npm_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    codex_js.parent.mkdir(parents=True)
    codex_js.write_text("console.log('codex');\n", encoding="utf-8")

    for ext in (".cmd", ".ps1", ".bat"):
        shim = npm_dir / f"codex{ext}"
        shim.write_text("@echo off\n", encoding="utf-8")
        monkeypatch.setenv("CODEX_PATH", str(shim))

        def _fake_which(name: str):
            if name == "node":
                return "C:/nodejs/node.exe"
            return None

        with (
            patch("sys.platform", "win32"),
            patch("shutil.which", side_effect=_fake_which),
        ):
            assert _resolve_codex_launcher(str(shim)) == ["C:/nodejs/node.exe", str(codex_js)]

            def _fake_run(cmd, **kwargs):
                if cmd[-2:] == ["exec", "--help"]:
                    return MagicMock(
                        returncode=0,
                        stdout="--ignore-user-config --strict-config --sandbox --ephemeral",
                        stderr="",
                    )
                if cmd[-2:] == ["features", "list"]:
                    feats = "\n".join([
                        "shell_tool enabled",
                        "unified_exec enabled",
                        "shell_snapshot enabled",
                        "exec_policy enabled",
                        "apply_patch_freeform enabled",
                        "multi_agent enabled",
                        "apps enabled",
                        "plugins enabled",
                    ])
                    return MagicMock(returncode=0, stdout=feats, stderr="")
                return MagicMock(returncode=0, stdout='{"ok": true}', stderr="")

            with patch("subprocess.run", side_effect=_fake_run) as mock_run:
                assert detect_llm_cli(no_tools=True) == "codex"
                out = invoke_llm_cli("codex", "hi", no_tools=True)
                assert out == '{"ok": true}'
                exec_cmd = mock_run.call_args_list[-1].args[0]
                assert exec_cmd[:2] == ["C:/nodejs/node.exe", str(codex_js)]


# ---------------------------------------------------------------------------
# 2. cli_paper.py: gap analysis enforces no_tools=True
# ---------------------------------------------------------------------------


def test_cli_paper_gaps_enforces_no_tools_and_rejects_gemini(tmp_path: Path, capsys):
    from research_hub.cli_paper import _cmd_paper_gaps

    cfg = SimpleNamespace(
        raw=tmp_path / "raw",
        hub=tmp_path / "hub",
        research_hub_dir=tmp_path / ".research_hub",
    )
    for slug in ("floods", "llm"):
        cdir = cfg.raw / slug
        cdir.mkdir(parents=True)
        (cdir / "p1.md").write_text(
            "---\ntitle: Study\nyear: 2025\ndoi: 10.1000/1\n---\n\n## Key Findings\n- Finding\n",
            encoding="utf-8",
        )
        (cfg.hub / slug).mkdir(parents=True)

    seen_detect_kwargs: list[dict] = []
    seen_invoke_kwargs: list[dict] = []

    def _fake_detect(*, no_tools: bool = False):
        seen_detect_kwargs.append({"no_tools": no_tools})
        return "claude"

    def _fake_invoke(cli_name: str, prompt: str, timeout_sec: float = 180.0, *, no_tools: bool = False):
        seen_invoke_kwargs.append({"cli": cli_name, "no_tools": no_tools})
        return "### Gaps\n- Gap 1\n"

    with (
        patch("research_hub.llm_cli.detect_llm_cli", side_effect=_fake_detect),
        patch("research_hub.llm_cli.invoke_llm_cli", side_effect=_fake_invoke),
    ):
        _cmd_paper_gaps(cfg, SimpleNamespace(cluster="floods", compare_cluster=None, no_llm=False, llm_cli=None))
        _cmd_paper_gaps(cfg, SimpleNamespace(cluster="floods", compare_cluster="llm", no_llm=False, llm_cli=None))

    assert seen_detect_kwargs == [{"no_tools": True}, {"no_tools": True}]
    assert seen_invoke_kwargs == [
        {"cli": "claude", "no_tools": True},
        {"cli": "claude", "no_tools": True},
    ]

    # Real invoke_llm_cli with --llm-cli gemini is rejected cleanly via no_tools=True
    with patch("shutil.which", return_value="/usr/bin/gemini"):
        _cmd_paper_gaps(cfg, SimpleNamespace(cluster="floods", compare_cluster="llm", no_llm=False, llm_cli="gemini"))
    assert "no-tool" in capsys.readouterr().err

    # Legacy zero-arg monkeypatch for detect_llm_cli still works
    with (
        patch("research_hub.llm_cli.detect_llm_cli", lambda: "claude"),
        patch("research_hub.llm_cli.invoke_llm_cli", side_effect=_fake_invoke),
    ):
        _cmd_paper_gaps(cfg, SimpleNamespace(cluster="floods", compare_cluster=None, no_llm=False, llm_cli=None))
    assert seen_invoke_kwargs[-1] == {"cli": "claude", "no_tools": True}


# ---------------------------------------------------------------------------
# 3. agent_chat.py: CLI isolation & Zotero preview failure gate
# ---------------------------------------------------------------------------


def test_agent_chat_cli_isolation_and_gemini_rejection(tmp_path: Path, monkeypatch):
    from research_hub.workspace.agent_chat import WorkspaceAgentBridge

    ws, _ = _seed_project(tmp_path / "ws")
    bridge = WorkspaceAgentBridge(ws)

    monkeypatch.delenv("CODEX_PATH", raising=False)
    with patch("shutil.which", side_effect=lambda name: "/usr/bin/gemini" if name == "gemini" else None):
        st = bridge.status()
        assert st["detected_cli"] is None
        by_id = {e["id"]: e for e in st["available_engines"]}
        assert by_id["gemini"]["available"] is False

        with pytest.raises(WorkspaceError) as exc_info:
            bridge.chat("proj-v160", {"message": "hello", "engine": "gemini"})
        assert exc_info.value.code == "cli_unavailable"

        # engine="auto" uses detect_llm_cli(no_tools=True) and never invokes gemini
        auto_res = bridge.chat("proj-v160", {"message": "unmatched natural query", "engine": "auto"})
        assert auto_res["engine_used"] == "fast"

    # Unverified codex failing no_tools=True check raises cli_unavailable when explicitly requested
    with (
        patch("shutil.which", side_effect=lambda name: "/usr/bin/codex" if name == "codex" else None),
        patch("subprocess.run", return_value=MagicMock(returncode=1, stdout="", stderr="no flags")),
    ):
        with pytest.raises(WorkspaceError) as exc_codex:
            bridge.chat("proj-v160", {"message": "summarize", "engine": "codex"})
        assert exc_codex.value.code == "cli_unavailable"

    # _plan_via_cli routes through invoke_llm_cli(..., timeout_sec=60.0, no_tools=True)
    with (
        patch("shutil.which", side_effect=lambda name: "/usr/bin/claude" if name == "claude" else None),
        patch(
            "research_hub.workspace.agent_chat.invoke_llm_cli",
            return_value='{"reply": "Isolated ok", "actions": []}',
        ) as mock_inv,
    ):
        res = bridge.chat("proj-v160", {"message": "summarize papers", "engine": "claude"})
        assert res["engine_used"] == "claude"
        assert res["reply"] == "Isolated ok"
        mock_inv.assert_called_once()
        assert mock_inv.call_args.kwargs["no_tools"] is True
        assert mock_inv.call_args.kwargs["timeout_sec"] == 60.0


def test_agent_chat_zotero_preview_failure_invalidates_live_action_and_apply_gate(tmp_path: Path):
    from research_hub.workspace.agent_chat import WorkspaceAgentBridge

    ws, _ = _seed_project(tmp_path / "ws")

    # 1. sync_hooks=None drops live sync_zotero action
    bridge_no_hooks = WorkspaceAgentBridge(ws, sync_hooks=None)
    res_none = bridge_no_hooks.chat("proj-v160", {"message": "正式寫入同步 Zotero", "engine": "fast"})
    assert res_none["proposed_actions"] == []
    assert res_none["requires_confirmation"] is False
    assert "Dry-run" in res_none["reply"]

    # 2. Exception during preview drops live action
    failing_hooks = MagicMock()
    failing_hooks.sync_zotero.side_effect = WorkspaceError("Zotero unavailable", "zotero_unavailable")
    bridge_exc = WorkspaceAgentBridge(ws, sync_hooks=failing_hooks)
    res_exc = bridge_exc.chat("proj-v160", {"message": "正式寫入同步 Zotero", "engine": "fast"})
    assert res_exc["proposed_actions"] == []
    assert res_exc["requires_confirmation"] is False
    assert "invalidated" in res_exc["reply"]

    # 3. missing_credentials / non-ready / missing digest fields drop live action
    for bad_preview in (
        {"ok": True, "status": "missing_credentials", "source_revisions": {"a": "b"}},
        {"ok": True, "status": "ready", "destination_library": "", "plan_digest": "x", "source_revisions": {"a": "b"}},
        {"ok": True, "status": "ready", "destination_library": "user:1", "plan_digest": "", "source_revisions": {"a": "b"}},
        {"ok": True, "status": "ready", "destination_library": "user:1", "plan_digest": "x", "source_revisions": {}},
    ):
        hooks = MagicMock()
        hooks.sync_zotero.return_value = bad_preview
        bridge_bad = WorkspaceAgentBridge(ws, sync_hooks=hooks)
        res_bad = bridge_bad.chat("proj-v160", {"message": "正式寫入同步 Zotero", "engine": "fast"})
        assert res_bad["proposed_actions"] == []
        assert res_bad["requires_confirmation"] is False

    # 4. apply() rejects live sync_zotero missing verified preview digest even with valid outer digest
    from research_hub.workspace.core import digest as ws_digest

    valid_hooks = MagicMock()
    bridge_apply = WorkspaceAgentBridge(ws, sync_hooks=valid_hooks)
    unverified_actions = [{"type": "sync_zotero", "dry_run": False, "summary": "live write"}]
    outer_digest = ws_digest({"project_id": "proj-v160", "actions": unverified_actions})
    with pytest.raises(WorkspaceError) as exc_apply:
        bridge_apply.apply(
            "proj-v160",
            {"proposed_actions": unverified_actions, "expected_plan_digest": outer_digest},
        )
    assert exc_apply.value.code == "stale_preview"
    valid_hooks.sync_zotero.assert_not_called()


# ---------------------------------------------------------------------------
# 4. notebooklm/client.py & auth.py
# ---------------------------------------------------------------------------


def test_notebooklm_client_source_id_and_locked_notebook_resolution(tmp_path: Path):
    from research_hub.notebooklm.client import NotebookLMClient, NotebookLMError

    state_file = tmp_path / "state.json"
    state_file.write_text("{}", encoding="utf-8")

    notebooks = [
        SimpleNamespace(id="nb-1", title="Shared Title", url="https://notebooklm.google.com/notebook/nb-1"),
        SimpleNamespace(id="nb-2", title="Shared Title", url="https://notebooklm.google.com/notebook/nb-2"),
    ]
    created_nb = SimpleNamespace(id="nb-new", title="Shared Title", url="https://notebooklm.google.com/notebook/nb-new")

    async def _list_nb():
        return notebooks

    async def _create_nb(title: str):
        return created_nb

    async def _add_text(nb_id: str, title: str, content: str):
        return SimpleNamespace(id="nlm-src-999", title=title)

    fake_upstream = SimpleNamespace(
        notebooks=SimpleNamespace(list=_list_nb, create=_create_nb),
        sources=SimpleNamespace(add_text=_add_text),
    )

    with patch("research_hub.notebooklm.client._UpstreamClient.from_storage", return_value=fake_upstream):
        client = NotebookLMClient(state_file)
        try:
            assert client.get_notebook_by_id("nb-2").notebook_id == "nb-2"
            assert client.get_notebook_by_id("nb-missing") is None

            # Locked notebook ID resolves strictly by ID
            resolved = client.resolve_project_notebook("Renamed Title", locked_notebook_id="nb-2")
            assert resolved.notebook_id == "nb-2"

            # Missing locked ID refuses to hijack colliding title
            with pytest.raises(NotebookLMError, match="refusing to hijack"):
                client.resolve_project_notebook("Shared Title", locked_notebook_id="nb-deleted")

            # Empty locked ID creates a dedicated notebook instead of sharing a colliding title
            fresh = client.resolve_project_notebook("Shared Title", locked_notebook_id="")
            assert fresh.notebook_id == "nb-new"

            # UploadResult exposes real nlm source_id
            up = client.upload_source("nb-2", text="body", title="Paper 1")
            assert up.ok is True
            assert up.source_id == "nlm-src-999"

            # Error path also captures exc.source_id when present
            async def _add_fail(nb_id: str, title: str, content: str):
                err = RuntimeError("post-commit error")
                err.source_id = "nlm-src-partial"  # type: ignore[attr-defined]
                raise err

            fake_upstream.sources.add_text = _add_fail
            up_err = client.upload_source("nb-2", text="body", title="Paper 2")
            assert up_err.ok is False
            assert up_err.retryable is False
            assert up_err.source_id == "nlm-src-partial"
        finally:
            client.close()


def test_notebooklm_auth_tightens_permissions_on_import_and_browser_login(tmp_path: Path, monkeypatch):
    from research_hub.notebooklm import auth as nlm_auth
    import research_hub.security as sec_mod

    chmod_calls: list[tuple[Path, int]] = []
    monkeypatch.setattr(sec_mod, "chmod_sensitive", lambda p, *, mode: chmod_calls.append((Path(p), mode)))

    src_dir = tmp_path / "src_session"
    (src_dir / "Default").mkdir(parents=True)
    (src_dir / "Default" / "Cookies").write_bytes(b"cookie-db")
    src_state = tmp_path / "src_state.json"
    src_state.write_text('{"cookies": []}', encoding="utf-8")

    dest_dir = tmp_path / "dest" / "default"
    dest_state = tmp_path / "dest" / "state.json"
    res = nlm_auth.import_session(src_dir, src_state, dest_dir, dest_state)
    assert res.ok is True
    assert (dest_state, 0o600) in chmod_calls
    assert (dest_state.parent, 0o700) in chmod_calls
    assert (dest_dir, 0o700) in chmod_calls
    assert (dest_dir / "Default" / "Cookies", 0o600) in chmod_calls

    chmod_calls.clear()
    browser_state = tmp_path / "browser" / "state.json"

    def _fake_run(cmd, check=False):
        browser_state.write_text('{"cookies":[{"name":"SID"}]}', encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(nlm_auth.subprocess, "run", _fake_run)
    rc = nlm_auth.login_from_browser(browser_state, browser="chrome")
    assert rc == 0
    assert (browser_state.parent, 0o700) in chmod_calls
    assert (browser_state, 0o600) in chmod_calls


# ---------------------------------------------------------------------------
# 5. sync_hooks.py: NotebookLM & Zotero progressive receipts, locking, digests
# ---------------------------------------------------------------------------


def test_upload_notebooklm_progressive_receipt_locked_id_and_partial_failure(tmp_path: Path, monkeypatch):
    _, hooks, _, _, ids = _setup_sync_hooks(tmp_path, num_sources=2)
    import research_hub.notebooklm.auth as nlm_auth_mod
    import research_hub.notebooklm.client as nlm_client_mod

    monkeypatch.setattr(nlm_auth_mod, "ensure_session_health", lambda sf: {"ok": True})

    receipt_path = hooks.workspace.root / ".research" / "exports" / "notebooklm-proj-v160" / "upload_receipt.json"
    resolve_calls: list[dict] = []

    class _InterruptingNlmClient:
        def __init__(self, sf, headless=True, timeout_sec=120):
            pass

        def resolve_project_notebook(self, title: str, *, locked_notebook_id: str = ""):
            resolve_calls.append({"title": title, "locked": locked_notebook_id})
            return SimpleNamespace(
                notebook_id="nb-locked-777",
                name=title,
                url="https://notebooklm.google.com/notebook/nb-locked-777",
            )

        def list_sources(self, notebook_id: str):
            return []

        def upload_source(self, notebook_id: str, *, text: str = "", title: str = "", **kw):
            if "001" in title:
                return SimpleNamespace(ok=True, source_id="nlm-src-001", error="")
            raise RuntimeError("network drop mid-upload")

        def close(self):
            pass

    monkeypatch.setattr(nlm_client_mod, "NotebookLMClient", _InterruptingNlmClient)
    with pytest.raises(WorkspaceError):
        hooks.upload_notebooklm("proj-v160", {})

    assert resolve_calls == [{"title": "[Research Hub] v1.6.0 Sync & Isolation", "locked": ""}]
    assert receipt_path.is_file()
    saved_after_interrupt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert saved_after_interrupt["notebook_id"] == "nb-locked-777"
    assert saved_after_interrupt["ok"] is False
    assert saved_after_interrupt["status"] == "partial_failure"
    assert len(saved_after_interrupt["uploaded_sources"]) == 1
    assert saved_after_interrupt["uploaded_sources"][0]["nlm_source_id"] == "nlm-src-001"

    # Second call with a non-throwing partial failure passes locked_notebook_id and returns ok=False
    class _PartialFailNlmClient:
        def __init__(self, sf, headless=True, timeout_sec=120):
            pass

        def resolve_project_notebook(self, title: str, *, locked_notebook_id: str = ""):
            resolve_calls.append({"title": title, "locked": locked_notebook_id})
            return SimpleNamespace(
                notebook_id="nb-locked-777",
                name=title,
                url="https://notebooklm.google.com/notebook/nb-locked-777",
            )

        def list_sources(self, notebook_id: str):
            return [SimpleNamespace(id="nlm-src-001", title="Hydrology Study 001")]

        def upload_source(self, notebook_id: str, *, text: str = "", title: str = "", **kw):
            return SimpleNamespace(ok=False, source_id="", error="source quota reached")

        def close(self):
            pass

    monkeypatch.setattr(nlm_client_mod, "NotebookLMClient", _PartialFailNlmClient)
    res_partial = hooks.upload_notebooklm("proj-v160", {})
    assert resolve_calls[-1]["locked"] == "nb-locked-777"
    assert res_partial["ok"] is False
    assert res_partial["status"] == "failed"
    assert res_partial["code"] == "nlm_upload_failed"
    assert res_partial["skipped_duplicates"] == 1
    assert len(res_partial["failed_sources"]) == 1
    assert res_partial["uploaded_sources"][0]["nlm_source_id"] == "nlm-src-001"


def test_sync_zotero_batch_receipt_reconciliation_and_digest_bindings(tmp_path: Path, monkeypatch):
    import research_hub.workspace.sync_hooks as sync_hooks_mod

    ws, hooks, _, _, ids = _setup_sync_hooks(tmp_path, num_sources=55)
    receipt_path = ws.root / ".research" / "exports" / "zotero" / "proj-v160" / "sync_receipt.json"

    batches_seen: list[int] = []

    class _FailSecondBatchZotero:
        def __init__(self, lib_id: str, lib_type: str, api_key: str):
            pass

        def items(self, q: str = "", limit: int = 5):
            return []

        def collections(self):
            return [{"key": "COL_A", "data": {"key": "COL_A", "name": "[Research Hub] v1.6.0 Sync & Isolation"}}]

        def create_collections(self, cols: list[dict]):
            raise AssertionError("COL_A already exists")

        def create_items(self, items_list: list[dict]):
            batches_seen.append(len(items_list))
            if len(batches_seen) == 2:
                raise RuntimeError("transient 503 on batch 2")
            return {
                "successful": {str(i): {"key": f"ZKEY_{i:03d}"} for i in range(len(items_list))},
                "failed": {},
            }

        def update_item(self, item: dict):
            return True

    monkeypatch.setattr(sync_hooks_mod, "_get_zotero_client", _FailSecondBatchZotero)
    with pytest.raises(WorkspaceError):
        hooks.sync_zotero("proj-v160", {"dry_run": False})

    assert batches_seen == [50, 5]
    assert receipt_path.is_file()
    saved_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert len(saved_receipt["confirmed_items"]) == 50
    assert saved_receipt["status"] == "partial_failure"

    # Retry reconciles against sync_receipt.json and only creates the remaining 5 items (one rejects -> ok=False)
    retry_batches: list[list[dict]] = []

    class _RetryPartialZotero:
        def __init__(self, lib_id: str, lib_type: str, api_key: str):
            pass

        def items(self, q: str = "", limit: int = 5):
            return []

        def collections(self):
            return [{"key": "COL_A", "data": {"key": "COL_A", "name": "[Research Hub] v1.6.0 Sync & Isolation"}}]

        def create_collections(self, cols: list[dict]):
            raise AssertionError("COL_A already exists")

        def create_items(self, items_list: list[dict]):
            retry_batches.append(items_list)
            return {
                "successful": {str(i): {"key": f"ZRETRY_{i}"} for i in range(len(items_list) - 1)},
                "failed": {str(len(items_list) - 1): {"code": 400, "message": "Bad DOI (zot-v160-secret)"}},
            }

        def update_item(self, item: dict):
            return True

    monkeypatch.setattr(sync_hooks_mod, "_get_zotero_client", _RetryPartialZotero)
    preview_retry = hooks.sync_zotero("proj-v160", {"dry_run": True})
    assert preview_retry["would_create"] == 5
    assert preview_retry["duplicates"] == 50
    assert preview_retry["collection_key"] == "COL_A"

    res_retry = hooks.sync_zotero(
        "proj-v160",
        {
            "dry_run": False,
            "expected_library": preview_retry["destination_library"],
            "expected_revisions": preview_retry["source_revisions"],
            "expected_plan_digest": preview_retry["plan_digest"],
        },
    )
    assert len(retry_batches) == 1 and len(retry_batches[0]) == 5
    assert res_retry["ok"] is False
    assert res_retry["status"] == "partial_failure"
    assert res_retry["code"] == "zotero_partial_failure"
    assert res_retry["created_count"] == 4
    assert res_retry["failed_count"] == 1
    assert len(res_retry["failed_items"]) == 1
    assert "zot-v160-secret" not in json.dumps(res_retry)


def test_sync_zotero_all_failed_sets_ok_false_and_collection_attach_receipt(tmp_path: Path, monkeypatch):
    import research_hub.workspace.sync_hooks as sync_hooks_mod

    ws, hooks, _, _, ids = _setup_sync_hooks(tmp_path, num_sources=2)
    receipt_path = ws.root / ".research" / "exports" / "zotero" / "proj-v160" / "sync_receipt.json"

    class _RejectAllZotero:
        def __init__(self, lib_id: str, lib_type: str, api_key: str):
            pass

        def items(self, q: str = "", limit: int = 5):
            return []

        def collections(self):
            return [{"key": "COL_X", "data": {"key": "COL_X", "name": "[Research Hub] v1.6.0 Sync & Isolation"}}]

        def create_collections(self, cols: list[dict]):
            raise AssertionError("Should not create")

        def create_items(self, items_list: list[dict]):
            return {
                "successful": {},
                "failed": {str(i): {"code": 400, "message": "Rejected"} for i in range(len(items_list))},
            }

        def update_item(self, item: dict):
            return True

    monkeypatch.setattr(sync_hooks_mod, "_get_zotero_client", _RejectAllZotero)
    fail_res = hooks.sync_zotero("proj-v160", {"dry_run": False})
    assert fail_res["ok"] is False
    assert fail_res["status"] == "failed"
    assert fail_res["code"] == "zotero_sync_failed"
    assert len(fail_res["failed_items"]) == 2
    assert receipt_path.is_file()


def test_sync_zotero_plan_digest_invalidates_on_collection_or_remote_key_change(tmp_path: Path, monkeypatch):
    import research_hub.workspace.sync_hooks as sync_hooks_mod

    _, hooks, _, _, ids = _setup_sync_hooks(tmp_path, num_sources=1)
    state = {"col_key": "COL_1", "item_key": "ITEM_1"}

    class _DynamicRemoteZotero:
        def __init__(self, lib_id: str, lib_type: str, api_key: str):
            pass

        def items(self, q: str = "", limit: int = 5):
            return [
                {
                    "key": state["item_key"],
                    "data": {
                        "key": state["item_key"],
                        "title": "Hydrology Study 001",
                        "DOI": "10.1000/v160-001",
                        "collections": [],
                    },
                }
            ]

        def collections(self):
            return [{"key": state["col_key"], "data": {"key": state["col_key"], "name": "[Research Hub] v1.6.0 Sync & Isolation"}}]

        def create_collections(self, cols: list[dict]):
            raise AssertionError("Should not create")

        def update_item(self, item: dict):
            return True

    monkeypatch.setattr(sync_hooks_mod, "_get_zotero_client", _DynamicRemoteZotero)
    preview = hooks.sync_zotero("proj-v160", {"dry_run": True, "selected_source_ids": [ids[0]]})
    assert preview["collection_key"] == "COL_1"
    assert preview["items"][0]["remote_key"] == "ITEM_1"

    # Mutate remote collection key -> must fail stale_preview
    state["col_key"] = "COL_2"
    with pytest.raises(WorkspaceError) as exc_col:
        hooks.sync_zotero(
            "proj-v160",
            {
                "dry_run": False,
                "selected_source_ids": [ids[0]],
                "expected_library": preview["destination_library"],
                "expected_revisions": preview["source_revisions"],
                "expected_plan_digest": preview["plan_digest"],
            },
        )
    assert exc_col.value.code == "stale_preview"

    # Restore collection key, mutate matched remote item key -> must fail stale_preview
    state["col_key"] = "COL_1"
    state["item_key"] = "ITEM_2"
    with pytest.raises(WorkspaceError) as exc_item:
        hooks.sync_zotero(
            "proj-v160",
            {
                "dry_run": False,
                "selected_source_ids": [ids[0]],
                "expected_library": preview["destination_library"],
                "expected_revisions": preview["source_revisions"],
                "expected_plan_digest": preview["plan_digest"],
            },
        )
    assert exc_item.value.code == "stale_preview"


# ---------------------------------------------------------------------------
# 6. zotero/client.py: encrypted flat zotero_api_key decryption
# ---------------------------------------------------------------------------


def test_zotero_client_decrypts_flat_config_and_legacy_api_keys(tmp_path: Path, monkeypatch):
    from research_hub import config as hub_config
    from research_hub.security.secret_box import encrypt
    from research_hub.zotero import client as zotero_client

    monkeypatch.delenv("ZOTERO_API_KEY", raising=False)
    monkeypatch.delenv("ZOTERO_LIBRARY_ID", raising=False)
    monkeypatch.delenv("ZOTERO_LIBRARY_TYPE", raising=False)
    monkeypatch.setattr(zotero_client, "_read_env_file", lambda: {})

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    cfg_path = cfg_dir / "config.json"
    encrypted_flat = encrypt("decrypted-flat-key", cfg_dir)
    cfg_path.write_text(
        json.dumps({"zotero_api_key": encrypted_flat, "zotero_library_id": "111222"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(hub_config, "_resolve_config_path", lambda: cfg_path)

    api_key, lib_id, _ = zotero_client._load_credentials()
    assert api_key == "decrypted-flat-key"
    assert lib_id == "111222"

    # Legacy fallback flat key decryption
    cfg_path.write_text("{}", encoding="utf-8")
    encrypted_legacy = encrypt("decrypted-legacy-key", cfg_dir)
    legacy_path = tmp_path / "legacy.json"
    legacy_path.write_text(
        json.dumps({"zotero_api_key": encrypted_legacy, "zotero_library_id": "333444"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(zotero_client, "_LEGACY_ZOTERO_SKILL_CONFIG", legacy_path)
    api_key_leg, lib_id_leg, _ = zotero_client._load_credentials()
    assert api_key_leg == "decrypted-legacy-key"
    assert lib_id_leg == "333444"


# ---------------------------------------------------------------------------
# 7. writing.py: MLA inline citation formatting
# ---------------------------------------------------------------------------


def test_build_inline_citation_mla_author_page_format():
    from research_hub.writing import build_inline_citation

    assert build_inline_citation({"authors": "Doe, Jane", "year": "2025"}, style="mla") == "(Doe)"
    assert build_inline_citation({"authors": "Doe, Jane; Roe, Alex", "year": "2025"}, style="mla") == "(Doe and Roe)"
    assert build_inline_citation({"authors": "Doe, Jane; Roe, Alex; Poe, Sam", "year": "2025"}, style="mla") == "(Doe et al.)"
    assert build_inline_citation({"authors": "Doe, Jane", "year": "2025", "page": "42"}, style="mla") == "(Doe 42)"


# ---------------------------------------------------------------------------
# 8. .github/workflows/publish.yml: PyPI SHA-256 verification gate
# ---------------------------------------------------------------------------


def test_publish_workflow_verifies_hosted_pypi_sha256():
    workflow_path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "publish.yml"
    parsed = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    steps = parsed["jobs"]["publish"]["steps"]
    names = [s.get("name", "") for s in steps]
    assert "Verify hosted PyPI wheel & sdist SHA-256" in names
    build_idx = names.index("Build")
    pub_idx = names.index("Publish to PyPI")
    verify_idx = names.index("Verify hosted PyPI wheel & sdist SHA-256")
    assert build_idx < pub_idx < verify_idx

    record_run = "\n".join(s.get("run", "") for s in steps[build_idx + 1 : pub_idx])
    assert "sha256" in record_run.lower()

    verify_run = steps[verify_idx]["run"]
    assert "https://pypi.org/pypi/research-hub-pipeline/" in verify_run
    assert "digests" in verify_run and "sha256" in verify_run
    assert ".whl" in verify_run


def test_upload_notebooklm_concurrent_calls_create_single_notebook(tmp_path: Path, monkeypatch):
    import threading
    from research_hub.notebooklm import auth as nlm_auth
    from research_hub.notebooklm import client as nlm_client_mod

    ws, hooks, state_file, _, _ = _setup_sync_hooks(tmp_path, num_sources=2)
    state_file.write_text(json.dumps({"cookies": [{"name": "SID", "value": "v"}]}), encoding="utf-8")
    monkeypatch.setattr(nlm_auth, "ensure_session_health", lambda sf: {"ok": True})

    nb_lock = threading.Lock()
    created_notebooks: list[str] = []
    uploaded_per_nb: list[str] = []
    first_entered = threading.Event()

    class _ConcurrentNlmClient:
        def __init__(self, state_path, headless=True, timeout_sec=120):
            pass

        def resolve_project_notebook(self, title: str, *, locked_notebook_id: str = ""):
            with nb_lock:
                if locked_notebook_id:
                    return SimpleNamespace(
                        notebook_id=locked_notebook_id,
                        name=title,
                        url=f"https://notebooklm.google.com/notebook/{locked_notebook_id}",
                    )
                nb_id = f"nb-single-{len(created_notebooks) + 1}"
                created_notebooks.append(nb_id)
                first_entered.set()
                return SimpleNamespace(
                    notebook_id=nb_id,
                    name=title,
                    url=f"https://notebooklm.google.com/notebook/{nb_id}",
                )

        def list_sources(self, notebook_id: str):
            return [SimpleNamespace(id=f"s-{i}", title=t) for i, t in enumerate(uploaded_per_nb)]

        def upload_source(self, notebook_id: str, *, text: str = "", title: str = "", **kw):
            uploaded_per_nb.append(title)
            return SimpleNamespace(ok=True, source_id=f"nlm-{len(uploaded_per_nb)}")

        def close(self):
            pass

    monkeypatch.setattr(nlm_client_mod, "NotebookLMClient", _ConcurrentNlmClient)

    results: list[dict] = []
    errors: list[Exception] = []

    def _worker() -> None:
        try:
            results.append(hooks.upload_notebooklm("proj-v160", {}))
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t1.start()
    first_entered.wait(timeout=5)
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert not errors
    assert len(results) == 2
    assert created_notebooks == ["nb-single-1"]
    assert {r["notebook_id"] for r in results} == {"nb-single-1"}
    assert sum(r["uploaded_count"] for r in results) == 2
    assert sum(r["skipped_duplicates"] for r in results) == 2


def test_sync_zotero_recreates_deleted_remote_item_despite_receipt(tmp_path: Path, monkeypatch):
    import research_hub.workspace.sync_hooks as sync_hooks_mod

    ws, hooks, _, _, _ = _setup_sync_hooks(tmp_path, num_sources=1)
    remote_items: dict[str, dict] = {}
    counter = {"n": 0}

    class _VerifyItemZotero:
        def __init__(self, lib_id: str, lib_type: str, api_key: str):
            pass

        def items(self, q: str = "", limit: int = 5):
            return []

        def item(self, key: str):
            if key not in remote_items:
                raise RuntimeError("HTTP 404 Not Found")
            return remote_items[key]

        def collections(self):
            return [{"key": "COL_DEL", "data": {"key": "COL_DEL", "name": "[Research Hub] v1.6.0 Sync & Isolation"}}]

        def create_items(self, items_list: list[dict]):
            created = {}
            for i, it in enumerate(items_list):
                counter["n"] += 1
                zkey = f"ZDEL_{counter['n']}"
                remote_items[zkey] = {"key": zkey, "data": {**it, "key": zkey}}
                created[str(i)] = {"key": zkey}
            return {"successful": created, "failed": {}}

        def update_item(self, item: dict):
            return True

    monkeypatch.setattr(sync_hooks_mod, "_get_zotero_client", _VerifyItemZotero)
    first = hooks.sync_zotero("proj-v160", {"dry_run": False})
    assert first["created_count"] == 1

    # Simulate item permanently deleted (or marked deleted=1) remotely while sync_receipt.json still exists
    remote_items.clear()
    preview_after_delete = hooks.sync_zotero("proj-v160", {"dry_run": True})
    assert preview_after_delete["would_create"] == 1
    assert preview_after_delete["duplicates"] == 0

    recreated = hooks.sync_zotero("proj-v160", {"dry_run": False})
    assert recreated["created_count"] == 1
    assert "ZDEL_2" in remote_items

    # Now mark trashed/deleted=1 -> still schedules create rather than skipping
    remote_items["ZDEL_2"]["data"]["deleted"] = 1
    preview_trashed = hooks.sync_zotero("proj-v160", {"dry_run": True})
    assert preview_trashed["would_create"] == 1
